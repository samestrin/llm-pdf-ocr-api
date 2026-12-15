import base64
import json
import re
import socket
import threading
import time

import pymupdf
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from llm_pdf_ocr.app import app
from llm_pdf_ocr.extract import (
    Document,
    ErrorCode,
    Fallback,
    Method,
    MethodChoice,
    Page,
    PageError,
    extract_pdf,
    render_json,
    render_markdown,
)
from llm_pdf_ocr.jobs import JobStore

ATTACK = "<img src=x onerror=alert(1)>"
PAGE_ONE = "Page one says hello from the text layer of this document."
PAGE_TWO = "Page two carries on with a second paragraph of real text."


@pytest.fixture(scope="session")
def live_server():
    """The app on a free local port, for tests that need a real browser."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser.new_page()
        browser.close()


@pytest.fixture
def dialogs(page):
    """Every alert, confirm or prompt the page opens."""
    seen = []
    page.on("dialog", lambda dialog: (seen.append(dialog.message), dialog.dismiss()))
    return seen


def _pdf(*texts: str | None) -> bytes:
    """One page per text; `None` is a page with only an image, so no text layer."""
    doc = pymupdf.open()
    for text in texts:
        page = doc.new_page(width=400, height=300)
        if text is None:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
            pix.clear_with(200)
            page.insert_image(page.rect, pixmap=pix)
        else:
            page.insert_textbox(pymupdf.Rect(20, 20, 380, 280), text, fontname="helv")
    data = doc.tobytes()
    doc.close()
    return data


def _extract(page, base: str, data: bytes, method: str = "text_layer", fmt: str = "markdown"):
    page.goto(base + "/")
    page.set_input_files(
        "#file", {"name": "doc.pdf", "mimeType": "application/pdf", "buffer": data}
    )
    page.select_option("#format", fmt)
    page.select_option("#method", method)
    page.click("#submit")


def _done(page) -> None:
    expect(page.locator("#status")).to_have_text(re.compile(r"^Done"), timeout=20_000)


def test_root_loads_in_a_real_browser(live_server, page):
    response = page.goto(live_server + "/")

    assert response is not None and response.status == 200
    assert page.locator("form").count() == 1


def test_three_pages_end_to_end_each_with_its_image_method_and_failure(live_server, page):
    data = _pdf(PAGE_ONE, PAGE_TWO, None)

    _extract(page, live_server, data)
    _done(page)

    cards = page.locator(".page-result")
    expect(cards).to_have_count(3)
    for n in (1, 2, 3):
        card = cards.nth(n - 1)
        expect(card.locator("h3")).to_have_text(f"Page {n}")
        expect(card.locator(".method")).to_have_text("Method: Text layer")
        image = card.locator("img.page-image")
        assert re.fullmatch(rf"/v1/jobs/[\w-]+/pages/{n}\.png", image.get_attribute("src"))
        page.wait_for_function(
            "(img) => img.complete && img.naturalWidth > 0", arg=image.element_handle()
        )
    expect(cards.nth(0).locator(".text")).to_have_text(PAGE_ONE)
    expect(cards.nth(1).locator(".text")).to_have_text(PAGE_TWO)
    for ok in (0, 1):
        expect(cards.nth(ok)).not_to_have_class(re.compile("failed"))
        expect(cards.nth(ok).locator(".failure")).to_have_count(0)

    failed = cards.nth(2)
    expect(failed).to_have_class(re.compile("failed"))
    expect(failed.locator(".failure")).to_contain_text("no_text_layer")
    expect(failed.locator(".failure")).to_contain_text("the page has no usable text layer")
    expect(failed.locator(".text")).to_have_count(0)
    expect(page.locator("#status")).to_contain_text("1 failed")

    expected = render_markdown(extract_pdf(data, method=MethodChoice.TEXT_LAYER))
    assert page.locator("#result").text_content() == expected


def test_json_output_is_the_document_the_api_returns(live_server, page):
    data = _pdf(PAGE_ONE)

    _extract(page, live_server, data, fmt="json")
    _done(page)

    shown = json.loads(page.locator("#result").text_content())
    assert shown["page_count"] == 1
    assert shown["pages"][0]["text"] == PAGE_ONE
    assert shown["pages"][0]["method"] == "text_layer"


def test_progress_comes_from_the_jobs_api(live_server, page):
    polls = []

    def running_once(route):
        polls.append(route.request.url)
        if len(polls) > 1:
            return route.continue_()
        body = {"status": "running", "pages_total": 3, "pages_done": 1, "result": None}
        return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route(re.compile(r"/v1/jobs/[\w-]+$"), running_once)
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO, PAGE_ONE))

    expect(page.locator("#status")).to_have_text("Reading page 2 of 3…")
    expect(page.locator("#status .thinking-dot")).to_have_count(3)
    expect(page.locator("#progress")).to_be_visible()
    assert page.locator("#progress").evaluate("(p) => [p.value, p.max]") == [1, 3]
    _done(page)
    expect(page.locator("#progress")).to_be_hidden()


def _first_poll(page, body: dict) -> None:
    """Answer the first `GET /v1/jobs/{id}` with `body`; later polls reach the server."""
    polls = []

    def handle(route):
        polls.append(route.request.url)
        if len(polls) > 1:
            return route.continue_()
        return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route(re.compile(r"/v1/jobs/[\w-]+$"), handle)


def test_progress_is_indeterminate_until_the_job_knows_its_pages(live_server, page):
    # A first job leaves the bar at a value; the second must not show that stale value.
    _first_poll(page, {"status": "running", "pages_total": 3, "pages_done": 2, "result": None})
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)
    page.unroute_all()
    _first_poll(page, {"status": "running", "pages_total": None, "pages_done": 0, "result": None})
    page.click("#submit")

    expect(page.locator("#status")).to_have_text("Reading…")
    expect(page.locator("#progress")).to_be_visible()
    assert page.locator("#progress").get_attribute("value") is None
    _done(page)


def test_a_failed_job_shows_its_message_and_no_result(live_server, page):
    error = {"code": "job_failed", "message": "the job could not be completed"}
    _first_poll(page, {"status": "failed", "pages_total": 1, "pages_done": 1, "error": error})
    _extract(page, live_server, _pdf(PAGE_ONE))

    status = page.locator("#status")
    expect(status).to_have_text("the job could not be completed")
    expect(status).to_have_class(re.compile("error"))
    expect(page.locator("#results")).to_be_hidden()
    expect(page.locator("#progress")).to_be_hidden()
    expect(page.locator("#submit")).to_be_enabled()


def test_model_confidence_and_fallback_are_shown_as_render_markdown_shows_them(live_server, page):
    vision_failed = PageError(code=ErrorCode.VISION_FAILED, message="the model timed out")
    doc = Document(
        pages=[
            Page(number=1, status="ok", method=Method.VISION, model="m-one", text=PAGE_ONE),
            Page(
                number=2,
                status="ok",
                method=Method.TESSERACT,
                text=PAGE_TWO,
                confidence=0.87,
                fallback=Fallback(method=Method.VISION, model="m-one", error=vision_failed),
            ),
        ]
    )
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 2,
            "pages_done": 2,
            "result": json.loads(render_json(doc)),
            "error": None,
        },
    )
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)

    cards = page.locator(".page-result")
    expect(cards.nth(0).locator(".method")).to_have_text("Method: Vision model · Model: m-one")
    expect(cards.nth(0).locator(".fallback")).to_have_count(0)
    expect(cards.nth(1).locator(".method")).to_have_text("Method: Tesseract · Confidence: 0.87")
    expect(cards.nth(1).locator(".fallback")).to_have_text(
        "Read with Tesseract because vision (m-one) failed (vision_failed): the model timed out"
    )
    assert page.locator("#result").text_content() == render_markdown(doc)


def test_page_text_is_shown_literally_and_runs_no_script(live_server, page, dialogs):
    _extract(page, live_server, _pdf(ATTACK))
    _done(page)

    text = page.locator(".page-result .text")
    expect(text).to_have_text(ATTACK)
    assert text.locator("img").count() == 0
    assert page.locator("#results img:not(.page-image)").count() == 0
    assert ATTACK in page.locator("#result").text_content()
    assert page.locator("#result img").count() == 0
    page.wait_for_timeout(300)  # time for an injected handler to fire, if one existed
    assert dialogs == []


def test_an_expired_job_shows_an_error_never_an_empty_result(live_server, page):
    saved = app.state.jobs
    app.state.jobs = JobStore(max_jobs=3, ttl=0)  # a job expires the moment it ends
    try:
        _extract(page, live_server, _pdf(PAGE_ONE))

        status = page.locator("#status")
        expect(status).to_have_class(re.compile("error"), timeout=20_000)
        expect(status).to_contain_text("expired")
    finally:
        app.state.jobs.shutdown()
        app.state.jobs = saved
    expect(page.locator("#results")).to_be_hidden()
    expect(page.locator(".page-result")).to_have_count(0)
    expect(page.locator("#result")).to_be_hidden()
    expect(page.locator("#progress")).to_be_hidden()
    expect(page.locator("#submit")).to_be_enabled()


def test_a_page_image_that_is_gone_says_so(live_server, page):
    page.route(re.compile(r"/pages/\d+\.png$"), lambda route: route.fulfill(status=404))
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)

    card = page.locator(".page-result")
    expect(card.locator(".no-image")).to_have_text("Image not available")
    expect(card.locator("img")).to_have_count(0)
    expect(card.locator(".text")).to_have_text(PAGE_ONE)


def test_a_page_past_the_image_budget_says_so_and_shows_its_text(live_server, page):
    saved = app.state.jobs
    app.state.jobs = JobStore(max_jobs=3, ttl=60, max_image_bytes=1)  # no page image fits
    try:
        _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
        _done(page)
    finally:
        app.state.jobs.shutdown()
        app.state.jobs = saved

    cards = page.locator(".page-result")
    expect(cards).to_have_count(2)
    for n, text in enumerate((PAGE_ONE, PAGE_TWO)):
        expect(cards.nth(n).locator(".no-image")).to_have_text("Image not available")
        expect(cards.nth(n).locator("img")).to_have_count(0)
        expect(cards.nth(n).locator(".text")).to_have_text(text)


def _result_doc(live_server, page, fmt="markdown"):
    data = _pdf(PAGE_ONE, PAGE_TWO)
    _extract(page, live_server, data, fmt=fmt)
    _done(page)
    return extract_pdf(data, method=MethodChoice.TEXT_LAYER)


def test_copy_puts_the_markdown_on_the_clipboard(live_server, page):
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=live_server)
    doc = _result_doc(live_server, page, fmt="json")  # copy is Markdown whatever is shown
    page.click("#copy")

    expect(page.locator("#status")).to_have_text("Markdown copied.")
    assert page.evaluate("navigator.clipboard.readText()") == render_markdown(doc)


def test_each_download_delivers_a_file_with_the_matching_content(live_server, page):
    doc = _result_doc(live_server, page)

    with page.expect_download() as info:
        page.click("#download-md")
    md = info.value
    assert md.suggested_filename == "result.md"
    assert open(md.path(), encoding="utf-8").read() == render_markdown(doc)

    with page.expect_download() as info:
        page.click("#download-json")
    js = info.value
    assert js.suggested_filename == "result.json"
    assert json.load(open(js.path(), encoding="utf-8")) == json.loads(render_json(doc))


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_both_themes_apply(live_server, page, scheme):
    page.emulate_media(color_scheme=scheme)
    page.goto(live_server + "/")
    background = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert background == {"light": "rgb(244, 245, 247)", "dark": "rgb(15, 17, 21)"}[scheme]


def test_no_horizontal_scroll_at_phone_width(live_server, page):
    page.set_viewport_size({"width": 375, "height": 800})
    _extract(page, live_server, _pdf(PAGE_ONE, "x" * 400))
    _done(page)

    widths = page.evaluate(
        "[document.documentElement.scrollWidth, document.documentElement.clientWidth]"
    )
    assert widths[0] <= widths[1] == 375


_WIDTHS = "[document.documentElement.scrollWidth, document.documentElement.clientWidth]"
CONTROLS = {
    "theme-toggle",
    "file",
    "sample",
    "format",
    "method",
    "submit",
    "copy",
    "download-md",
    "download-json",
}


def test_no_horizontal_scroll_at_the_narrowest_phone_width(live_server, page):
    page.set_viewport_size({"width": 320, "height": 640})
    page.goto(live_server + "/")
    empty = page.evaluate(_WIDTHS)
    assert empty[0] <= empty[1] == 320

    _extract(page, live_server, _pdf(PAGE_ONE, "x" * 400))
    _done(page)
    done = page.evaluate(_WIDTHS)
    assert done[0] <= done[1] == 320


# The element that shows the ring: the file input is visually hidden, so its drop zone does.
_RING = """() => {
  const focused = document.activeElement;
  const shown = focused.id === "file" ? focused.closest(".drop") : focused;
  const style = getComputedStyle(shown);
  return {id: focused.id, style: style.outlineStyle, width: parseFloat(style.outlineWidth)};
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_control_shows_a_focus_ring_when_reached_by_keyboard(live_server, page, scheme):
    page.emulate_media(color_scheme=scheme)
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)

    rings = {}
    for _ in range(20):
        page.keyboard.press("Tab")
        ring = page.evaluate(_RING)
        if ring["id"] in CONTROLS:
            rings[ring["id"]] = ring

    assert set(rings) == CONTROLS
    for ring in rings.values():
        assert ring["style"] not in ("none", "auto") and ring["width"] >= 2, ring


def test_before_a_file_is_chosen_the_page_says_what_to_do_and_the_limits(live_server, page):
    page.goto(live_server + "/")

    empty = page.locator("#empty")
    expect(empty).to_be_visible()
    expect(empty).to_contain_text("Extract")
    expect(page.locator(".drop-hint")).to_have_text(re.compile(r"50 MB.*500 pages"))
    expect(page.locator("#status")).to_be_hidden()
    expect(page.locator("#results")).to_be_hidden()

    page.set_input_files(
        "#file", {"name": "doc.pdf", "mimeType": "application/pdf", "buffer": b"x"}
    )
    expect(empty).to_be_hidden()


def test_a_rejected_upload_shows_the_apis_message_and_request_id(live_server, page):
    with page.expect_response(re.compile(r"/v1/jobs$")) as info:
        _extract(page, live_server, b"this is not a pdf")
    response = info.value
    assert response.status == 400
    error = response.json()["error"]

    status = page.locator("#status")
    expect(status).to_have_class(re.compile("error"))
    expect(status).to_contain_text(error["message"])
    expect(status).to_contain_text(f"Request ID: {error['request_id']}")
    expect(page.locator("#results")).to_be_hidden()
    expect(page.locator("#submit")).to_be_enabled()


@pytest.mark.parametrize("path", [r"/v1/jobs$", r"/v1/jobs/[\w-]+$"])
def test_a_network_failure_shows_a_plain_message(live_server, page, path):
    page.route(re.compile(path), lambda route: route.abort("internetdisconnected"))
    _extract(page, live_server, _pdf(PAGE_ONE))

    status = page.locator("#status")
    expect(status).to_have_text("Could not reach the service. Check the connection and try again.")
    expect(status).to_have_class(re.compile("error"))
    expect(page.locator("#results")).to_be_hidden()
    expect(page.locator("#progress")).to_be_hidden()
    expect(page.locator("#submit")).to_be_enabled()


def _tab_to(page, element_id: str) -> None:
    for _ in range(30):  # a whole lap of the page: the header alone has six stops
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement.id") == element_id:
            return
    raise AssertionError(f"#{element_id} is not reachable with Tab")


def test_the_whole_flow_works_with_the_keyboard_alone(live_server, page):
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=live_server)
    data = _pdf(PAGE_ONE, PAGE_TWO)
    page.goto(live_server + "/")

    _tab_to(page, "file")
    with page.expect_file_chooser() as chooser:
        page.keyboard.press("Space")
    chooser.value.set_files({"name": "doc.pdf", "mimeType": "application/pdf", "buffer": data})
    expect(page.locator("#drop-text")).to_have_text("doc.pdf")

    _tab_to(page, "format")
    page.keyboard.press("ArrowDown")  # Markdown -> JSON
    expect(page.locator("#format")).to_have_value("json")
    _tab_to(page, "method")
    page.keyboard.press("ArrowDown")  # Auto -> Text layer
    expect(page.locator("#method")).to_have_value("text_layer")
    _tab_to(page, "submit")
    page.keyboard.press("Enter")
    _done(page)
    assert json.loads(page.locator("#result").text_content())["page_count"] == 2

    doc = extract_pdf(data, method=MethodChoice.TEXT_LAYER)
    _tab_to(page, "copy")
    page.keyboard.press("Enter")
    expect(page.locator("#status")).to_have_text("Markdown copied.")
    assert page.evaluate("navigator.clipboard.readText()") == render_markdown(doc)
    for button, name in (("download-md", "result.md"), ("download-json", "result.json")):
        _tab_to(page, button)
        with page.expect_download() as info:
            page.keyboard.press("Space")
        assert info.value.suggested_filename == name


_DARK = "matchMedia('(prefers-color-scheme: dark)').matches"


def test_every_control_has_an_accessible_name(live_server, page):
    page.route(
        "**/v1/capabilities",
        lambda route: route.fulfill(
            json={
                "methods": ["auto", "text_layer", "tesseract", "vision"],
                "models": ["m-one"],
                "presets": PRESETS,
                "notice": NOTICE,  # a public demo: the key panel is shown
            }
        ),
    )
    _extract(page, live_server, _pdf(PAGE_ONE), method="vision")
    expect(page.locator("#model")).to_be_visible()
    page.unroute_all()
    page.select_option("#method", "text_layer")
    page.click("#submit")
    _done(page)
    page.select_option("#method", "vision")  # the model picker is shown again

    controls = page.locator("input, select, button")
    ids = [controls.nth(n).get_attribute("id") for n in range(controls.count())]
    key = {"key-preset", "key-input", "key-remember", "key-clear"}
    find = {"find-input", "find-prev", "find-next"}
    assert set(ids) == CONTROLS | key | find | {"menu-toggle", "model"}
    # The menu button shows only below 48rem; its name is checked at 375 px.
    names = {
        "theme-toggle": "Light theme" if page.evaluate(_DARK) else "Dark theme",
        "file": "PDF file",
        "sample": "Try a sample",
        "format": "Output",
        "method": "Method",
        "model": "Model",
        "submit": "Extract",
        "find-input": "Find in result",
        "find-prev": "Previous match",
        "find-next": "Next match",
        "copy": "Copy Markdown",
        "download-md": "Download Markdown",
        "download-json": "Download JSON",
        "key-preset": "Provider",
        "key-input": "API key",
        "key-remember": "Remember on this device",
        "key-clear": "Clear key",
    }
    for element_id, name in names.items():
        expect(page.locator(f"#{element_id}")).to_have_accessible_name(name)


def test_status_changes_are_announced_and_results_are_not_read_out(live_server, page):
    page.goto(live_server + "/")

    status = page.locator("#status")
    assert status.get_attribute("role") == "status"
    assert status.get_attribute("aria-live") == "polite"
    # A whole document in a live region would be read out in one go.
    assert page.locator("[aria-live] #results, [aria-live] #empty").count() == 0


# The WCAG contrast ratio of every visible piece of the page's own text against the
# colour behind it (walking up to the first ancestor with a background).
_CONTRAST = """(selectors) => {
  const rgba = (s) => {
    const [r, g, b, a = 1] = s.match(/[\\d.]+/g).map(Number);
    return [r, g, b, a];
  };
  const over = (top, under) => top.slice(0, 3).map((c, i) => c * top[3] + under[i] * (1 - top[3]));
  const lum = (rgb) => {
    const [r, g, b] = rgb.map((c) => {
      c /= 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const background = (node) => {
    const layers = [];
    for (let n = node; n; n = n.parentElement) {
      const bg = rgba(getComputedStyle(n).backgroundColor);
      if (bg[3] > 0) layers.push(bg);
      if (bg[3] === 1) break;
    }
    let colour = [255, 255, 255];
    for (const layer of layers.reverse()) colour = over(layer, colour);
    return colour;
  };
  const own = (node) =>
    [...node.childNodes].some((c) => c.nodeType === Node.TEXT_NODE && c.textContent.trim());
  const nodes = [...document.querySelectorAll("body *")].filter(
    (n) => (own(n) || n.matches(selectors)) && n.checkVisibility() && !n.disabled
      && !n.closest("option, script, style")
  );
  return nodes.map((n) => {
    const bg = background(n);
    const fg = over(rgba(getComputedStyle(n).color), bg);
    const [hi, lo] = [lum(fg), lum(bg)].sort((a, b) => b - a);
    return { what: n.id || n.className || n.tagName, ratio: (hi + 0.05) / (lo + 0.05) };
  });
}"""


def _contrast(page) -> list[dict]:
    return page.evaluate(_CONTRAST, "select")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_pages_own_text_meets_wcag_aa_contrast_in_both_themes(live_server, page, scheme):
    page.emulate_media(color_scheme=scheme)
    page.goto(live_server + "/")
    seen = _contrast(page)  # the empty state

    _extract(page, live_server, b"this is not a pdf")  # the error state
    expect(page.locator("#status")).to_have_class(re.compile("error"))
    seen += _contrast(page)

    _extract(page, live_server, _pdf(PAGE_ONE, None))  # a result with a failed page
    _done(page)
    seen += _contrast(page)
    page.hover("#drop")
    seen += _contrast(page)

    whats = {s["what"] for s in seen}
    assert {"status", "drop-hint", "empty", "submit", "failure", "method", "text"} <= whats
    low = [s for s in seen if s["ratio"] < 4.5]
    assert low == [], low


@pytest.fixture
def fresh_jobs():
    """An empty job store, so these tests do not depend on how many jobs earlier ones left."""
    saved = app.state.jobs
    app.state.jobs = JobStore(max_jobs=3, ttl=60)
    yield
    app.state.jobs.shutdown()
    app.state.jobs = saved


def _background(page) -> str:
    return page.evaluate("getComputedStyle(document.body).backgroundColor")


LIGHT_BG, DARK_BG = "rgb(244, 245, 247)", "rgb(15, 17, 21)"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_theme_toggle_names_its_action_switches_and_remembers(live_server, page, scheme):
    page.emulate_media(color_scheme=scheme)
    page.goto(live_server + "/")
    toggle = page.locator("#theme-toggle")
    other = "dark" if scheme == "light" else "light"
    expect(toggle).to_have_text(f"{other.capitalize()} theme")  # names what a click does

    toggle.click()

    expect(toggle).to_have_text(f"{scheme.capitalize()} theme")
    assert _background(page) == {"light": LIGHT_BG, "dark": DARK_BG}[other]
    assert page.evaluate("localStorage.getItem('theme')") == other
    page.reload()  # the saved choice wins over the system scheme
    assert _background(page) == {"light": LIGHT_BG, "dark": DARK_BG}[other]
    expect(page.locator("#theme-toggle")).to_have_text(f"{scheme.capitalize()} theme")


def test_the_header_names_the_app_with_its_mark(live_server, page):
    page.goto(live_server + "/")

    assert page.title() == "LLM PDF OCR"
    brand = page.locator("header.app-bar .app-brand")
    expect(brand).to_have_text("PDF OCR")
    expect(brand.locator("svg.logo-mark")).to_be_visible()
    fill = brand.locator(".logo-mark-page").evaluate("(p) => getComputedStyle(p).fill")
    assert fill == "rgb(109, 40, 217)"  # the violet accent, #6D28D9


_BOX = "(el) => { const r = el.getBoundingClientRect(); return [r.left, r.width, r.height]; }"


def test_at_1600_px_the_content_is_76rem_wide_under_a_56_px_sticky_bar(live_server, page):
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(live_server + "/")

    left, width, _ = page.locator("#main-content > :first-child").evaluate(_BOX)
    assert width == 1216 and left == (1600 - 1216) / 2
    bar = page.locator("header.app-bar")
    assert bar.evaluate(_BOX) == [0, 1600, 56]
    assert bar.evaluate("(h) => getComputedStyle(h).position") == "sticky"
    # The bar's own row is the content's 1216 px box, its 16 px padding inside, so the
    # name and the toggle sit 16 px in from the content edges (the shell list, EST-10789).
    assert page.locator(".app-bar-row").evaluate(_BOX)[:2] == [left, width]
    assert page.locator(".app-brand").evaluate(_BOX)[0] == left + 16
    toggle = page.locator("#theme-toggle").evaluate(_BOX)
    assert toggle[0] + toggle[1] == left + width - 16 and toggle[2] == 42

    nav = page.locator("header nav.app-nav")
    expect(nav).to_be_visible()
    expect(nav.get_by_role("link", name="Extract")).to_have_attribute("href", "/")
    expect(nav.get_by_role("link", name="Extract")).to_have_attribute("aria-current", "page")
    expect(nav.get_by_role("link", name="API reference")).to_have_attribute("href", "/docs")
    expect(page.locator("#menu-toggle")).to_be_hidden()
    page.keyboard.press("Tab")  # the skip link
    for name in ("PDF OCR", "Extract", "API reference"):  # each link in the bar shows a ring
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.textContent.trim()") == name
        assert page.evaluate(_RING)["style"] not in ("none", "auto")

    page.set_viewport_size({"width": 1600, "height": 400})  # short enough to scroll
    page.evaluate("window.scrollTo(0, 300)")
    assert page.evaluate("window.scrollY") == 300
    assert page.locator("header.app-bar").evaluate("(h) => h.getBoundingClientRect().top") == 0


_STYLE = """(el) => { const s = getComputedStyle(el); return {
  size: s.fontSize, weight: s.fontWeight, line: s.lineHeight, color: s.color,
  background: s.backgroundColor, margin: s.margin }; }"""


def test_the_app_name_is_22_px_bold_with_the_tight_line_height(live_server, page):
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(live_server + "/")

    brand = page.locator(".app-brand").evaluate(_STYLE)
    # The shell's --text-xl, --weight-bold, --leading-tight (22 x 1.25).
    assert (brand["size"], brand["weight"], brand["line"]) == ("22px", "650", "27.5px")


@pytest.mark.parametrize(
    ("scheme", "accent", "subtle"),
    [
        ("light", "rgb(109, 40, 217)", "rgb(241, 236, 253)"),  # #6d28d9 on #f1ecfd
        ("dark", "rgb(196, 181, 253)", "rgb(42, 33, 64)"),  # #c4b5fd on #2a2140
    ],
)
def test_the_active_nav_link_is_accent_on_the_subtle_accent(
    live_server, page, scheme, accent, subtle
):
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(live_server + "/")

    current = page.locator(".app-nav a[aria-current='page']").evaluate(_STYLE)
    assert (current["color"], current["background"]) == (accent, subtle)
    other = page.locator(".app-nav a:not([aria-current])").evaluate(_STYLE)
    assert other["background"] == "rgba(0, 0, 0, 0)"

    page.set_viewport_size({"width": 375, "height": 800})
    page.click("#menu-toggle")
    current = page.locator(".app-menu a[aria-current='page']").evaluate(_STYLE)
    assert (current["color"], current["background"]) == (accent, subtle)


def test_at_375_px_the_theme_toggle_comes_before_the_menu_button_at_the_right(live_server, page):
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(live_server + "/")

    toggle = page.locator("#theme-toggle").evaluate(_BOX)
    menu = page.locator("#menu-toggle").evaluate(_BOX)
    row = page.locator(".app-bar-row").evaluate(
        "(el) => el.getBoundingClientRect().right - parseFloat(getComputedStyle(el).paddingRight)"
    )
    assert toggle[0] + toggle[1] + 8 == menu[0]  # the right group's --space-2 gap
    assert menu[0] + menu[1] == row
    _tab_to(page, "theme-toggle")
    page.keyboard.press("Tab")
    expect(page.locator("#menu-toggle")).to_be_focused()


@pytest.mark.parametrize("width", [1280, 1600])
def test_the_title_and_tagline_sit_on_one_line_spaced_like_translate(live_server, page, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server + "/")

    title = page.locator("#main-content > :first-child")
    h1 = title.locator("h1")
    tagline = title.locator(".tagline")
    assert (h1.evaluate(_STYLE)["size"], h1.evaluate(_STYLE)["margin"]) == ("22px", "0px")
    style = tagline.evaluate(_STYLE)
    assert (style["size"], style["margin"]) == ("16px", "0px")
    assert style["color"] == "rgb(84, 90, 101)"  # --color-muted
    # main's 16 px top padding, the title and tagline in one baseline row 12 px apart,
    # then 16 px to the next block (the shell list, EST-10789).
    h1_box = h1.evaluate("(el) => el.getBoundingClientRect().toJSON()")
    tag_box = tagline.evaluate("(el) => el.getBoundingClientRect().toJSON()")
    assert h1_box["top"] == 56 + 16
    assert tag_box["height"] == 24  # one line
    assert tag_box["left"] == h1_box["right"] + 12
    title_bottom = title.evaluate("(el) => el.getBoundingClientRect().bottom")
    next_top = page.locator("#main-content > :first-child ~ :not([hidden])").first.evaluate(
        "(el) => el.getBoundingClientRect().top"
    )
    assert next_top - title_bottom == 16


def test_footer_links_are_muted_with_a_3_px_underline_offset(live_server, page):
    page.goto(live_server + "/")

    for name in ("MIT License", "API"):
        link = page.locator(".app-footer").get_by_role("link", name=name)
        style = link.evaluate(
            """(a) => { const s = getComputedStyle(a); return [s.color, s.textUnderlineOffset,
              getComputedStyle(a.closest('footer')).color]; }"""
        )
        assert style[0] == style[2] and style[1] == "3px", name


def test_primary_and_secondary_buttons_are_42_px_tall_with_16_px_text(live_server, page):
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(live_server + "/")

    # The spec's default button size: 24 px line + 16 px padding + 2 px border.
    for selector in ("#submit", "#sample"):  # primary button, button.secondary
        button = page.locator(selector)
        assert button.evaluate(_BOX)[2] == 42, selector
        assert button.evaluate("(b) => getComputedStyle(b).fontSize") == "16px", selector


def test_the_page_is_skip_link_header_main_and_footer_in_a_full_height_column(live_server, page):
    page.goto(live_server + "/")

    shell = page.evaluate(
        """() => {
          const main = document.getElementById("main-content");
          const column = main.parentElement;
          const style = getComputedStyle(column);
          return {
            children: [...column.children].map((el) => el.tagName.toLowerCase()
              + (el.className ? "." + el.className.split(" ")[0] : "")),
            display: style.display,
            direction: style.flexDirection,
            minHeight: style.minHeight === innerHeight + "px",
            height: column.getBoundingClientRect().height,
            grow: getComputedStyle(main).flexGrow,
            tabindex: main.getAttribute("tabindex"),
          };
        }"""
    )
    assert shell["children"] == ["a.skip-link", "header.app-bar", "main", "footer.app-footer"]
    assert (shell["display"], shell["direction"]) == ("flex", "column")
    assert shell["minHeight"] and shell["height"] >= 720  # 100vh
    assert shell["grow"] == "1" and shell["tabindex"] == "-1"

    # main opens with the title block: the h1, then the tagline.
    title = page.locator("#main-content > :first-child.title-block")
    first = title.locator("> :first-child")
    assert first.evaluate("(el) => el.tagName") == "H1"
    expect(first).to_have_text("PDF OCR")
    expect(title.locator("> :nth-child(2)")).to_have_text(
        "Self-hosted service that turns PDFs, scanned or not, into clean text."
    )
    assert page.locator("h1").count() == 1
    assert page.locator("section#output.panel").count() == 1
    assert page.locator("main#output").count() == 0
    assert page.locator("#main-content .app-layout #output").count() == 1


def test_the_footer_is_a_links_row_that_stacks_on_a_phone(live_server, page):
    page.goto(live_server + "/")
    page.set_viewport_size({"width": 1600, "height": 900})

    wide = page.locator(".app-footer-row").evaluate(
        """(el) => {
          const s = getComputedStyle(el);
          const copy = el.querySelector(".footer-copy").getBoundingClientRect();
          const nav = el.querySelector("nav").getBoundingClientRect();
          const link = el.querySelector(".footer-links a");
          return {
            display: s.display,
            justify: s.justifyContent,
            left: el.getBoundingClientRect().left,
            width: el.getBoundingClientRect().width,
            copyLeft: copy.left,
            copyLeftOfNav: copy.right <= nav.left,
            borderTop: getComputedStyle(el.parentElement).borderTopWidth,
            linkColor: getComputedStyle(link).color,
            footerColor: getComputedStyle(el.parentElement).color,
          };
        }"""
    )
    assert wide["display"] == "flex" and wide["justify"] == "space-between"
    # The row is the content's 1216 px box (76rem), its 16 px padding inside it.
    assert (wide["left"], wide["width"]) == ((1600 - 1216) / 2, 1216)
    assert wide["copyLeft"] == wide["left"] + 16
    assert wide["copyLeftOfNav"] and wide["borderTop"] == "1px"
    assert wide["linkColor"] == wide["footerColor"]  # links inherit the muted colour

    page.set_viewport_size({"width": 375, "height": 720})
    narrow = page.locator(".app-footer-row").evaluate(
        "(el) => [getComputedStyle(el).flexDirection, getComputedStyle(el).alignItems]"
    )
    assert narrow == ["column", "center"]


def test_the_skip_link_is_first_in_tab_order_and_moves_focus_to_main(live_server, page):
    page.goto(live_server + "/")

    page.keyboard.press("Tab")
    skip = page.locator(".skip-link")
    expect(skip).to_be_focused()
    expect(skip).to_have_text("Skip to main content")
    expect(skip).to_be_in_viewport()
    assert page.evaluate(_RING)["style"] not in ("none", "auto")

    page.keyboard.press("Enter")
    expect(page.locator("#main-content")).to_be_focused()
    page.keyboard.press("Tab")  # the next Tab lands in the form, not back in the header
    assert page.evaluate("document.activeElement.closest('main')?.id") == "main-content"


def test_the_toggle_still_switches_the_theme_from_the_bar(live_server, page):
    page.emulate_media(color_scheme="light")
    page.goto(live_server + "/")

    page.locator("header.app-bar #theme-toggle").click()

    assert _background(page) == DARK_BG
    bar = page.locator("header.app-bar").evaluate("(h) => getComputedStyle(h).backgroundColor")
    assert bar == "rgb(23, 26, 32)"  # the dark surface


@pytest.mark.parametrize("key", ["Enter", "Space"])
def test_at_375_px_the_menu_button_opens_and_closes_with_the_keyboard(live_server, page, key):
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(live_server + "/")

    button = page.locator("#menu-toggle")
    expect(button).to_be_visible()
    expect(button).to_have_accessible_name("Menu")
    # The name is the button's own (visually hidden) text, as in translate, not only an aria-label.
    assert button.text_content().strip() == "Menu"
    assert button.get_attribute("aria-label") is None
    menu = page.locator("#" + button.get_attribute("aria-controls"))
    expect(page.locator("header nav.app-nav")).to_be_hidden()
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(menu).to_be_hidden()

    _tab_to(page, "menu-toggle")
    page.keyboard.press(key)
    expect(button).to_have_attribute("aria-expanded", "true")
    expect(menu).to_be_visible()
    expect(menu.get_by_role("link", name="Extract")).to_have_attribute("href", "/")
    expect(menu.get_by_role("link", name="API reference")).to_have_attribute("href", "/docs")
    page.keyboard.press("Tab")
    expect(menu.get_by_role("link", name="Extract")).to_be_focused()

    page.keyboard.press("Shift+Tab")
    page.keyboard.press(key)
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(menu).to_be_hidden()

    page.keyboard.press(key)
    expect(button).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Tab")
    page.keyboard.press("Escape")  # Escape closes it and gives focus back to the button
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(menu).to_be_hidden()
    expect(button).to_be_focused()

    widths = page.evaluate(_WIDTHS)
    assert widths[0] <= widths[1] == 375
    assert page.locator("header.app-bar").evaluate(_BOX)[2] == 56


def test_widening_past_48rem_closes_the_menu_and_shows_the_nav(live_server, page):
    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(live_server + "/")
    page.click("#menu-toggle")
    expect(page.locator("#menu-toggle")).to_have_attribute("aria-expanded", "true")

    page.set_viewport_size({"width": 1024, "height": 800})

    expect(page.locator("header nav.app-nav")).to_be_visible()
    expect(page.locator("#app-menu")).to_be_hidden()
    expect(page.locator("#menu-toggle")).to_be_hidden()
    expect(page.locator("#menu-toggle")).to_have_attribute("aria-expanded", "false")


def test_try_a_sample_reads_the_bundled_pdf_without_a_file(live_server, page, fresh_jobs):
    page.goto(live_server + "/")
    page.click("#sample")
    _done(page)

    expect(page.locator("#drop-text")).to_have_text("sample.pdf")
    cards = page.locator(".page-result")
    expect(cards).to_have_count(4)
    expect(cards.nth(0).locator(".method")).to_have_text("Method: Text layer")
    expect(cards.nth(1).locator(".method")).to_contain_text("Method: Tesseract")


def test_while_the_sample_loads_no_other_file_can_be_picked_or_extracted(
    live_server, page, fresh_jobs
):
    held = []
    # Hold the sample download, as a slow connection would.
    page.route("**/static/samples/sample.pdf", lambda route: held.append(route))
    page.goto(live_server + "/")
    page.click("#sample")
    page.wait_for_function("() => document.getElementById('sample').disabled")

    expect(page.locator("#file")).to_be_disabled()
    expect(page.locator("#submit")).to_be_disabled()
    page.evaluate(  # a drop on the drop zone is ignored too
        """() => {
            const files = new DataTransfer();
            files.items.add(new File(["x"], "other.pdf", { type: "application/pdf" }));
            const drop = new DragEvent("drop", { dataTransfer: files, cancelable: true });
            document.getElementById("drop").dispatchEvent(drop);
        }"""
    )
    expect(page.locator("#drop-text")).not_to_have_text("other.pdf")
    page.evaluate("() => document.getElementById('extract').requestSubmit()")  # nor a submit
    assert page.locator("#status").inner_text() != "Pick a PDF first."

    assert held
    held[0].continue_()
    _done(page)
    expect(page.locator("#drop-text")).to_have_text("sample.pdf")
    expect(page.locator(".page-result")).to_have_count(4)
    for control in ("#file", "#submit", "#sample"):
        expect(page.locator(control)).to_be_enabled()


def test_the_empty_state_explains_each_method_and_the_vision_line_needs_a_model(live_server, page):
    page.goto(live_server + "/")
    methods = page.locator(".methods dt:visible")
    expect(methods).to_have_text(["Auto", "Text layer", "Tesseract"])
    page.route(
        "**/v1/capabilities",
        lambda route: route.fulfill(
            json={"methods": ["auto", "text_layer", "tesseract", "vision"], "models": ["m"]}
        ),
    )
    page.reload()
    expect(methods).to_have_text(["Auto", "Text layer", "Tesseract", "Vision model"])


def test_a_failure_is_a_banner(live_server, page, fresh_jobs):
    _extract(page, live_server, b"this is not a pdf")

    status = page.locator("#status")
    expect(status).to_have_class(re.compile("error"))
    border = status.evaluate("(s) => getComputedStyle(s).borderLeftWidth")
    assert border == "4px"
    assert status.evaluate("(s) => getComputedStyle(s).backgroundColor") != "rgba(0, 0, 0, 0)"


def test_at_desktop_width_each_page_image_sits_beside_its_text(live_server, page, fresh_jobs):
    page.set_viewport_size({"width": 1440, "height": 900})
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)

    card = page.locator(".page-result")
    image = card.locator(".page-figure").bounding_box()
    body = card.locator(".page-body").bounding_box()
    assert body["x"] >= image["x"] + image["width"]
    assert abs(body["y"] - image["y"]) < 2


def test_each_page_image_is_a_thumbnail_that_opens_full_size(live_server, page, fresh_jobs):
    page.set_viewport_size({"width": 1440, "height": 900})
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)

    card = page.locator(".page-result")
    image = card.locator("img.page-image")
    page.wait_for_function("(i) => i.complete && i.naturalWidth > 0", arg=image.element_handle())
    assert image.bounding_box()["height"] <= 240
    link = card.locator("a.page-link")
    assert link.get_attribute("href") == image.get_attribute("src")
    assert link.get_attribute("target") == "_blank"
    assert "noopener" in link.get_attribute("rel")


@pytest.mark.parametrize(
    ("texts", "line"), [((PAGE_ONE,), "Done: 1 page."), ((PAGE_ONE, PAGE_TWO), "Done: 2 pages.")]
)
def test_the_done_line_counts_pages_in_plain_english(live_server, page, fresh_jobs, texts, line):
    _extract(page, live_server, _pdf(*texts))

    expect(page.locator("#status")).to_have_text(line, timeout=20_000)


def test_the_vision_line_is_plain(live_server, page):
    page.goto(live_server + "/")

    expect(page.locator("#vision-help dd")).to_have_text(
        "An AI vision model reads the page image. The image is sent to that model."
    )


# Find in the result: a plain-text, case-insensitive search over the page texts and the
# Markdown or JSON output, entirely in the browser.


# Expected counts are worked out by hand from the texts, never computed with the same
# lowercase-and-count rule the page uses, so a case-mapping mistake cannot pass both sides.
# Each page text says "Page" once ("paragraph" is not a match). The Markdown output adds
# "## Page 1", "Page one", "## Page 2", "Page two"; the JSON output adds "pages", "page": 1,
# "Page one", "page": 2, "Page two", "page_count" and "failed_pages".
_PAGE_MARKS = {
    "markdown": ["Page", "Page", "Page", "Page", "Page", "Page"],
    "json": ["Page", "Page", "page", "page", "Page", "page", "Page", "page", "page"],
}


@pytest.mark.parametrize("fmt", ["markdown", "json"])
def test_find_highlights_every_match_in_the_page_texts_and_the_output(
    live_server, page, fresh_jobs, fmt
):
    _result_doc(live_server, page, fmt=fmt)
    output = page.locator("#result").text_content()
    expected = {"markdown": 6, "json": 9}[fmt]

    page.fill("#find-input", "page")

    expect(page.locator("#find-count")).to_have_text(f"1 of {expected}")
    marks = page.locator("mark.find-match")
    expect(marks).to_have_count(expected)
    assert marks.all_text_contents() == _PAGE_MARKS[fmt]
    expect(marks.nth(0)).to_have_class(re.compile(r"\bcurrent\b"))
    expect(page.locator(".page-result").nth(0).locator("mark")).to_have_count(1)
    expect(page.locator("#result mark")).to_have_count(expected - 2)
    # Highlighting never changes the text itself.
    expect(page.locator(".page-result").nth(0).locator(".text")).to_have_text(PAGE_ONE)
    assert page.locator("#result").text_content() == output
    expect(page.locator("#find-prev")).to_be_enabled()
    expect(page.locator("#find-next")).to_be_enabled()


def test_find_steps_with_keys_and_buttons_wrapping_and_scrolling(live_server, page, fresh_jobs):
    texts = [f"Needle number {n} hides on this page." for n in range(1, 7)]
    _extract(page, live_server, _pdf(*texts))
    _done(page)
    total = 12  # one match per page card, one per page in the Markdown output

    box = page.locator("#find-input")
    page.fill("#find-input", "needle")
    expect(page.locator("#find-count")).to_have_text(f"1 of {total}")

    box.press("Enter")
    expect(page.locator("#find-count")).to_have_text(f"2 of {total}")
    current = page.locator("mark.find-match.current")
    expect(current).to_have_count(1)
    expect(current).to_have_text("Needle")
    expect(current).to_be_in_viewport()
    expect(page.locator(".page-result").nth(1).locator("mark.current")).to_have_count(1)

    box.press("Shift+Enter")
    expect(page.locator("#find-count")).to_have_text(f"1 of {total}")
    box.press("Shift+Enter")  # before the first wraps to the last, in the output
    expect(page.locator("#find-count")).to_have_text(f"{total} of {total}")
    expect(page.locator("#result mark.current")).to_have_count(1)
    expect(page.locator("mark.current")).to_be_in_viewport()
    assert page.evaluate("window.scrollY") > 0

    page.click("#find-next")  # past the last wraps to the first
    expect(page.locator("#find-count")).to_have_text(f"1 of {total}")
    page.click("#find-prev")
    expect(page.locator("#find-count")).to_have_text(f"{total} of {total}")
    expect(page.locator("mark.current")).to_have_count(1)


def test_find_enter_right_after_typing_steps_without_waiting_for_the_debounce(
    live_server, page, fresh_jobs
):
    texts = [f"Needle number {n} hides on this page." for n in range(1, 7)]
    _extract(page, live_server, _pdf(*texts))
    _done(page)
    total = 12  # one match per page card, one per page in the Markdown output

    # Count every runFind execution, including the synchronous one stepFind runs when
    # Enter arrives before the debounce; the timer-based pass clock cannot see that one.
    assert page.evaluate("typeof window.runFind") == "function"
    page.evaluate("""() => {
      window.__findRuns = 0;
      const real = window.runFind;
      window.runFind = (...args) => {
        window.__findRuns += 1;
        return real(...args);
      };
    }""")
    # Type the whole query and press Enter in one JS turn, so the 150 ms debounce
    # cannot have fired: the step must search the new query itself, exactly once.
    page.evaluate("""() => {
      const input = document.getElementById("find-input");
      input.focus();
      for (const ch of "needle") {
        input.value += ch;
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
      input.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })
      );
    }""")

    expect(page.locator("#find-count")).to_have_text(f"2 of {total}")
    expect(page.locator("mark.find-match")).to_have_count(total)
    current = page.locator("mark.find-match.current")
    expect(current).to_have_count(1)
    expect(current).to_be_in_viewport()
    expect(page.locator(".page-result").nth(1).locator("mark.current")).to_have_count(1)
    assert page.evaluate("window.__findRuns") == 1
    page.wait_for_timeout(300)  # longer than the debounce: no second pass may arrive
    expect(page.locator("#find-count")).to_have_text(f"2 of {total}")
    assert page.evaluate("window.__findRuns") == 1


def test_find_escape_clears_the_query_and_every_highlight(live_server, page, fresh_jobs):
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    page.fill("#find-input", "page")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))

    page.locator("#find-input").press("Escape")

    expect(page.locator("#find-input")).to_have_value("")
    expect(page.locator("mark.find-match")).to_have_count(0)
    expect(page.locator("#find-count")).to_have_text("")
    expect(page.locator("#find-prev")).to_be_disabled()
    expect(page.locator("#find-next")).to_be_disabled()
    expect(page.locator(".page-result").nth(0).locator(".text")).to_have_text(PAGE_ONE)
    assert page.evaluate("document.activeElement.id") == "find-input"


def test_find_backspacing_to_an_empty_query_clears_and_the_page_stays_alive(
    live_server, page, fresh_jobs
):
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    output = page.locator("#result").text_content()
    box = page.locator("#find-input")
    box.fill("page")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))
    expect(page.locator("mark.find-match").first).to_be_visible()

    for _ in range(len("page")):  # delete the query the way a user does, key by key
        box.press("Backspace")

    expect(page.locator("#find-input")).to_have_value("")
    expect(page.locator("#find-count")).to_have_text("")
    expect(page.locator("mark.find-match")).to_have_count(0)
    expect(page.locator("#find-prev")).to_be_disabled()
    expect(page.locator("#find-next")).to_be_disabled()
    # The texts are restored exactly, and the page still responds and searches again.
    expect(page.locator(".page-result").nth(0).locator(".text")).to_have_text(PAGE_ONE)
    assert page.locator("#result").text_content() == output
    assert page.evaluate("1 + 1") == 2
    box.fill("hello")  # page one's text, and the same text in the Markdown output
    expect(page.locator("#find-count")).to_have_text("1 of 2")
    assert page.locator("mark.find-match").all_text_contents() == ["hello", "hello"]


def test_find_with_no_match_says_so_and_cannot_step(live_server, page, fresh_jobs):
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)

    page.fill("#find-input", "zzz-no-such-word")

    expect(page.locator("#find-count")).to_have_text("No matches")
    expect(page.locator("mark.find-match")).to_have_count(0)
    expect(page.locator("#find-prev")).to_be_disabled()
    expect(page.locator("#find-next")).to_be_disabled()
    page.locator("#find-input").press("Enter")
    expect(page.locator("#find-count")).to_have_text("No matches")

    page.fill("#find-input", "page")  # a new query searches again
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))


def test_find_is_literal_text_not_a_regex(live_server, page, fresh_jobs):
    text = "a.c and abc and a.c; 1.50 not 1x50; [x] not x; (y) not y."
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _extract(page, live_server, _pdf(text))
    _done(page)

    # The text appears twice: in the page card and in the Markdown output. "abc" and
    # "1x50" would match a regex but not the literal text.
    for query, expected in (("a.c", 4), ("A.C", 4), ("1.50", 2), ("[x]", 2), ("(y)", 2)):
        page.fill("#find-input", query)
        expect(page.locator("#find-count")).to_have_text(f"1 of {expected}")
        marks = page.locator("mark.find-match")
        expect(marks).to_have_count(expected)
        # Consecutive queries can share a count ("1 of 2"), so wait for the new marks
        # themselves, not only the count, before reading them.
        expect(marks.nth(0)).to_have_text(re.compile(rf"^{re.escape(query)}$", re.IGNORECASE))
        assert marks.all_text_contents() == [query.lower()] * expected
    assert errors == []


def _one_page_result(page, text: str) -> None:
    """Answer the first poll with a done job of one text-layer page that says `text`."""
    doc = Document(pages=[Page(number=1, status="ok", method=Method.TEXT_LAYER, text=text)])
    page.route(
        re.compile(r"/pages/\d+\.png$"),
        lambda route: route.fulfill(status=200, content_type="image/png", body=_PNG_1PX),
    )
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 1,
            "pages_done": 1,
            "result": json.loads(render_json(doc)),
            "error": None,
        },
    )


def test_find_highlights_the_original_text_when_lowercasing_expands_a_character(
    live_server, page, fresh_jobs
):
    # "İ" (U+0130) lowercases to two code units, "i" and a combining dot, so offsets into
    # the lowercased text run ahead of the original. The text is in the page card and in the
    # Markdown output, so every match below is found twice.
    text = "İİ needle and NEEDLE"
    _one_page_result(page, text)
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)
    marks = page.locator("mark.find-match")
    card = page.locator(".page-result").nth(0).locator(".text")

    page.fill("#find-input", "needle")
    expect(page.locator("#find-count")).to_have_text("1 of 4")
    assert marks.all_text_contents() == ["needle", "NEEDLE", "needle", "NEEDLE"]
    expect(card).to_have_text(text)

    page.fill("#find-input", "İİ")
    expect(page.locator("#find-count")).to_have_text("1 of 2")
    assert marks.all_text_contents() == ["İİ", "İİ"]
    expect(card).to_have_text(text)

    # "i" matches only the first half of each lowercased "İ": the mark takes the whole "İ".
    page.fill("#find-input", "i")
    expect(page.locator("#find-count")).to_have_text("1 of 4")
    assert marks.all_text_contents() == ["İ", "İ", "İ", "İ"]
    expect(card).to_have_text(text)


def test_find_matches_final_sigma_and_never_overlaps_inside_an_expanded_character(
    live_server, page, fresh_jobs
):
    # Each match is found twice: in the page card and in the Markdown output.
    text = "ΟΔΟΣ οδος İİİ"
    _one_page_result(page, text)
    _extract(page, live_server, _pdf(PAGE_ONE))
    _done(page)
    marks = page.locator("mark.find-match")
    card = page.locator(".page-result").nth(0).locator(".text")

    # Lowercased alone, "Σ" is "σ", while a typed word ends in "ς": both words match.
    page.fill("#find-input", "οδος")
    expect(page.locator("#find-count")).to_have_text("1 of 4")
    assert marks.all_text_contents() == ["ΟΔΟΣ", "οδος", "ΟΔΟΣ", "οδος"]
    expect(card).to_have_text(text)

    # A combining dot then "i" matches from inside the first "İ" into the second, so the
    # mark is "İİ". The next try, from the second "İ"'s own dot, would overlap that mark;
    # it is skipped, and the third "İ" alone cannot match.
    page.fill("#find-input", "\u0307i")
    expect(page.locator("#find-count")).to_have_text("1 of 2")
    assert marks.all_text_contents() == ["İİ", "İİ"]
    expect(card).to_have_text(text)


def test_find_never_sends_anything_to_the_server(live_server, page, fresh_jobs):
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    page.wait_for_load_state("networkidle")
    seen = []
    page.on("request", lambda request: seen.append(request.url))

    page.fill("#find-input", "page")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))
    box = page.locator("#find-input")
    box.press("Enter")
    box.press("Shift+Enter")
    page.click("#find-next")
    page.click("#find-prev")
    box.press("Escape")
    page.wait_for_timeout(300)  # longer than the debounce, so a late pass would show

    # Scrolling can load a lazy page thumbnail; that is the result's own image, not find
    # traffic. Nothing else may leave the page.
    assert [url for url in seen if not re.search(r"/pages/\d+\.png$", url)] == []


_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

# Measure the debounced highlight pass itself: wrap setTimeout so only the find box's
# 150 ms timer is timed. A wall-clock bound per keystroke would include the debounce and
# the CI runner's timer jitter; the work the box does per keystroke is what must be fast.
_FIND_PASS_CLOCK = """() => {
  window.__findPasses = [];
  const real = window.setTimeout.bind(window);
  window.setTimeout = (fn, ms, ...rest) => real(() => {
    if (ms !== 150) return fn();
    const start = performance.now();
    fn();
    window.__findPasses.push(performance.now() - start);
  }, ms, ...rest);
}"""


@pytest.mark.parametrize("fmt", ["markdown", "json"])
def test_find_on_500_pages_is_one_pass_per_burst_under_200_ms(live_server, page, fresh_jobs, fmt):
    doc = Document(
        pages=[
            Page(
                number=n,
                status="ok",
                method=Method.TEXT_LAYER,
                text=f"Page {n} of the long document hides a needle in its text.",
            )
            for n in range(1, 501)
        ]
    )
    page.route(
        re.compile(r"/pages/\d+\.png$"),
        lambda route: route.fulfill(status=200, content_type="image/png", body=_PNG_1PX),
    )
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 500,
            "pages_done": 500,
            "result": json.loads(render_json(doc)),
            "error": None,
        },
    )
    _extract(page, live_server, _pdf(PAGE_ONE), fmt=fmt)
    _done(page)
    expect(page.locator(".page-result")).to_have_count(500)
    expected = 1000  # one needle in each of the 500 page cards, and one in each page's output

    page.evaluate(_FIND_PASS_CLOCK)
    # A burst of keystrokes with no gap: the debounce must coalesce them into one pass.
    page.evaluate("""() => {
      const input = document.getElementById("find-input");
      input.focus();
      for (const ch of "needle") {
        input.value += ch;
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }""")
    expect(page.locator("#find-count")).to_have_text(f"1 of {expected}")
    expect(page.locator("mark.find-match")).to_have_count(expected)
    passes = page.evaluate("window.__findPasses")
    assert len(passes) == 1, passes
    assert passes[0] < 200, passes

    box = page.locator("#find-input")
    box.press("s")  # "needles": every highlight must be restored in one more pass
    expect(page.locator("#find-count")).to_have_text("No matches")
    expect(page.locator("mark.find-match")).to_have_count(0)
    box.press("Backspace")
    expect(page.locator("#find-count")).to_have_text(f"1 of {expected}")
    passes = page.evaluate("window.__findPasses")
    assert len(passes) == 3, passes
    assert all(t < 200 for t in passes), passes

    box.press("Enter")  # stepping moves the current mark, it never re-highlights
    expect(page.locator("#find-count")).to_have_text(f"2 of {expected}")
    assert len(page.evaluate("window.__findPasses")) == 3


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_find_box_and_highlights_meet_wcag_aa_in_both_themes(live_server, page, fresh_jobs, scheme):
    page.emulate_media(color_scheme=scheme)
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    page.fill("#find-input", "page")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))

    seen = page.evaluate(_CONTRAST, "select, #find-input")
    whats = {s["what"] for s in seen}
    assert {"find-input", "find-count", "find-prev", "find-next"} <= whats
    assert {"find-match", "find-match current"} <= whats
    low = [s for s in seen if s["ratio"] < 4.5]
    assert low == [], low


@pytest.mark.parametrize("width", [375, 320])
def test_find_bar_fits_and_steps_at_phone_width(live_server, page, fresh_jobs, width):
    page.set_viewport_size({"width": width, "height": 800})
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    page.fill("#find-input", "page")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))

    widths = page.evaluate(_WIDTHS)
    assert widths[0] <= widths[1] == width
    for selector in ("#find-input", "#find-count", "#find-prev", "#find-next"):
        box = page.locator(selector).bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, selector
    page.locator("#find-input").press("Enter")
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^2 of \d+$"))


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_find_controls_are_keyboard_reachable_with_a_focus_ring(
    live_server, page, fresh_jobs, scheme
):
    page.emulate_media(color_scheme=scheme)
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO))
    _done(page)
    page.fill("#find-input", "page")  # an active query enables the step buttons
    expect(page.locator("#find-count")).to_have_text(re.compile(r"^1 of \d+$"))

    for element_id in ("find-input", "find-prev", "find-next"):
        _tab_to(page, element_id)
        ring = page.evaluate(_RING)
        assert ring["id"] == element_id
        assert ring["style"] not in ("none", "auto") and ring["width"] >= 2, ring


# The key panel and reading a marked page with a vision model (epic 07 T3).

KEY = "sk-test-0123456789abcdef"
DEMO_CODE = "demo-code-42"
NOTICE = "Public demo: files are read here, never stored. " + ATTACK
REASON = "Tesseract confidence 0.31 is under 0.6"
VISION_TEXT = "Page two, as the vision model read it."
PRESETS = [
    {"id": "openai", "label": "OpenAI", "vision_model": "gpt-5-nano"},
    {"id": "openrouter", "label": "OpenRouter", "vision_model": "qwen/qwen3.7-flash"},
    {"id": "demo", "label": "Demo code", "vision_model": "demo-vision"},
]


def _capabilities(page, demo_available: bool = False, notice: str | None = NOTICE) -> None:
    """A public demo's capabilities: its notice, and demo codes when `demo_available`."""
    caps = {
        "methods": ["auto", "text_layer", "tesseract"],
        "models": [],
        "presets": PRESETS,
        "demo_available": demo_available,
        "notice": notice,
    }
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=caps))


def _marked_doc() -> Document:
    """Two pages: a text-layer page, then a Tesseract page marked as needing vision."""
    return Document(
        pages=[
            Page(number=1, status="ok", method=Method.TEXT_LAYER, text=PAGE_ONE),
            Page(
                number=2,
                status="ok",
                method=Method.TESSERACT,
                text="Pa9e tw0",
                confidence=0.31,
                needs_vision=True,
                needs_vision_reason=REASON,
            ),
        ]
    )


def _vision_page(model: str = "gpt-5-nano") -> dict:
    return {
        "page": 2,
        "status": "ok",
        "method": "vision",
        "model": model,
        "text": VISION_TEXT,
        "confidence": None,
        "error": None,
        "fallback": None,
        "needs_vision": False,
        "needs_vision_reason": None,
    }


def _marked_result(page, base: str, fmt: str = "markdown", **caps) -> None:
    """A done job whose page 2 is marked `needs_vision`, shown on the page."""
    _capabilities(page, **caps)
    page.route(
        re.compile(r"/pages/\d+\.png$"),
        lambda route: route.fulfill(status=200, content_type="image/png", body=_PNG_1PX),
    )
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 2,
            "pages_done": 2,
            "result": json.loads(render_json(_marked_doc())),
            "error": None,
        },
    )
    _extract(page, base, _pdf(PAGE_ONE, PAGE_TWO), method="auto", fmt=fmt)
    _done(page)


def _vision_route(page, answer) -> list:
    """Answer every vision read with `answer(route)`; return the requests it saw."""
    seen = []

    def handle(route):
        seen.append(route.request)
        return answer(route)

    page.route(re.compile(r"/v1/jobs/[\w-]+/pages/\d+/vision$"), handle)
    return seen


def _stored(page) -> dict:
    return page.evaluate(
        """() => ({
          session: sessionStorage.getItem("vision-keys"),
          local: localStorage.getItem("vision-keys"),
        })"""
    )


def test_the_notice_is_the_key_panels_first_muted_line_as_plain_text(live_server, page, dialogs):
    _capabilities(page)
    page.goto(live_server + "/")

    notice = page.locator('section[aria-label="Model access"] > #notice')
    expect(notice).to_be_visible()
    expect(notice).to_have_text(NOTICE)
    first = page.evaluate(
        "() => [...document.querySelector('#key-panel').children].find((c) => !c.hidden).id"
    )
    assert first == "notice"
    style = page.evaluate(
        """() => {
          const s = getComputedStyle(document.querySelector("#notice"));
          const probe = document.createElement("span");
          probe.style.color = "var(--color-muted)";
          probe.style.fontSize = "var(--text-sm)";
          document.body.append(probe);
          const want = getComputedStyle(probe);
          const out = {
            color: s.color === want.color,
            size: s.fontSize === want.fontSize,
            border: s.borderLeftWidth,
            background: s.backgroundColor,
          };
          probe.remove();
          return out;
        }"""
    )
    # A muted --text-sm line, not the old bar with its violet edge.
    assert style == {
        "color": True,
        "size": True,
        "border": "0px",
        "background": "rgba(0, 0, 0, 0)",
    }, style
    assert page.locator("header #notice, header .notice").count() == 0
    assert page.locator("#key-panel img").count() == 0
    assert dialogs == []


def test_no_notice_shows_nothing(live_server, page):
    _capabilities(page, demo_available=True, notice=None)
    page.goto(live_server + "/")
    expect(page.locator("#key-panel")).to_be_visible()  # capabilities have been applied
    expect(page.locator("#notice")).to_be_hidden()


def test_the_key_panel_is_open_above_the_form_with_its_controls_in_a_row(live_server, page):
    page.set_viewport_size({"width": 1280, "height": 900})
    _capabilities(page, demo_available=True)
    page.goto(live_server + "/")

    panel = page.locator('main section[aria-label="Model access"]')
    expect(panel).to_be_visible()
    expect(panel).to_have_id("key-panel")
    assert page.locator("details, summary").count() == 0
    for selector in ("#key-preset", "#key-input", "#key-remember", "#key-clear"):
        expect(panel.locator(selector)).to_be_visible()  # open, nothing to expand

    # Above the extract form and the results, across the content width.
    panel_box = panel.bounding_box()
    form_box = page.locator("#extract").bounding_box()
    layout_box = page.locator(".app-layout").bounding_box()
    assert panel_box["y"] + panel_box["height"] <= form_box["y"]
    assert abs(panel_box["width"] - layout_box["width"]) < 1

    # Provider, demo code / key, Remember, Clear: left to right on one row.
    boxes = [
        page.locator(s).bounding_box()
        for s in ("#key-preset", "#key-input", "label:has(#key-remember)", "#key-clear")
    ]
    for left, right in zip(boxes[:-1], boxes[1:], strict=True):
        assert left["x"] + left["width"] <= right["x"], (left, right)
        assert right["y"] < left["y"] + left["height"] and left["y"] < right["y"] + right["height"]


@pytest.mark.parametrize("width", [375, 767])
def test_below_48rem_the_key_panels_controls_stack_in_order(live_server, page, width):
    page.set_viewport_size({"width": width, "height": 900})
    _capabilities(page, demo_available=True)
    page.goto(live_server + "/")
    expect(page.locator("#key-panel")).to_be_visible()

    boxes = [
        page.locator(s).bounding_box()
        for s in ("#notice", "#key-preset", "#key-input", "label:has(#key-remember)", "#key-clear")
    ]
    for above, below in zip(boxes[:-1], boxes[1:], strict=True):
        assert above["y"] + above["height"] <= below["y"], (above, below)
    panel, form = (page.locator(s).bounding_box() for s in ("#key-panel", "#extract"))
    assert panel["y"] < form["y"]


def test_a_server_that_is_not_a_public_demo_shows_no_panel_and_no_read_button(
    live_server, page, fresh_jobs
):
    _capabilities(page, demo_available=False, notice=None)
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 2,
            "pages_done": 2,
            "result": json.loads(render_json(_marked_doc())),
            "error": None,
        },
    )
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO), method="auto")
    _done(page)

    expect(page.locator("#key-panel")).to_be_hidden()
    expect(page.locator(".needs-vision")).to_have_text(f"Needs a vision model: {REASON}")
    expect(page.locator(".read-vision")).to_be_hidden()


def test_the_provider_list_comes_from_capabilities_and_demo_only_when_available(live_server, page):
    _capabilities(page)
    page.goto(live_server + "/")
    options = page.locator("#key-preset option")
    expect(options).to_have_text(["OpenAI (gpt-5-nano)", "OpenRouter (qwen/qwen3.7-flash)"])
    expect(page.locator("#key-label")).to_have_text("API key")

    page.unroute_all()
    _capabilities(page, demo_available=True)
    page.reload()
    expect(options).to_have_text(
        ["OpenAI (gpt-5-nano)", "OpenRouter (qwen/qwen3.7-flash)", "Demo code"]
    )
    expect(page.locator("#key-preset")).to_have_value("demo")  # the demo, when there is one
    expect(page.locator("#key-label")).to_have_text("Demo code")
    page.select_option("#key-preset", "openai")
    expect(page.locator("#key-label")).to_have_text("API key")


def test_without_presets_there_is_no_panel_and_no_read_button(live_server, page, fresh_jobs):
    page.route(
        "**/v1/capabilities",
        lambda route: route.fulfill(json={"methods": ["auto"], "models": [], "presets": []}),
    )
    _first_poll(
        page,
        {
            "status": "done",
            "pages_total": 2,
            "pages_done": 2,
            "result": json.loads(render_json(_marked_doc())),
            "error": None,
        },
    )
    _extract(page, live_server, _pdf(PAGE_ONE, PAGE_TWO), method="auto")
    _done(page)

    expect(page.locator("#key-panel")).to_be_hidden()
    expect(page.locator(".needs-vision")).to_have_text(f"Needs a vision model: {REASON}")
    expect(page.locator(".read-vision")).to_be_hidden()


def test_the_key_is_kept_in_session_storage_by_default(live_server, page):
    _capabilities(page)
    page.goto(live_server + "/")
    page.select_option("#key-preset", "openrouter")
    page.fill("#key-input", KEY)

    stored = _stored(page)
    assert stored["local"] is None
    assert json.loads(stored["session"]) == {"preset": "openrouter", "keys": {"openrouter": KEY}}
    assert page.locator("#key-input").get_attribute("type") == "password"

    page.reload()  # the same tab keeps it
    expect(page.locator("#key-input")).to_have_value(KEY)
    expect(page.locator("#key-preset")).to_have_value("openrouter")
    expect(page.locator("#key-remember")).not_to_be_checked()


def test_remember_on_this_device_moves_the_key_to_local_storage(live_server, page):
    _capabilities(page)
    page.goto(live_server + "/")
    page.fill("#key-input", KEY)
    page.check("#key-remember")

    stored = _stored(page)
    assert stored["session"] is None
    assert json.loads(stored["local"]) == {"preset": "openai", "keys": {"openai": KEY}}

    page.evaluate("sessionStorage.clear()")  # as a new tab would start
    page.reload()
    expect(page.locator("#key-input")).to_have_value(KEY)
    expect(page.locator("#key-remember")).to_be_checked()

    page.uncheck("#key-remember")
    stored = _stored(page)
    assert stored["local"] is None
    assert json.loads(stored["session"])["keys"] == {"openai": KEY}


def test_each_provider_keeps_its_own_key_and_never_gets_another(live_server, page, fresh_jobs):
    _marked_result(page, live_server, demo_available=True)
    reads = _vision_route(page, lambda route: route.fulfill(json=_vision_page()))
    page.select_option("#key-preset", "openai")
    page.fill("#key-input", KEY)

    # Switching provider empties the field: the OpenAI key is not offered to the demo.
    page.select_option("#key-preset", "demo")
    expect(page.locator("#key-input")).to_have_value("")
    page.click(".read-vision")
    expect(page.locator("#key-input")).to_be_focused()
    assert reads == []
    assert json.loads(_stored(page)["session"]) == {"preset": "demo", "keys": {"openai": KEY}}

    page.fill("#key-input", DEMO_CODE)
    page.select_option("#key-preset", "openrouter")
    expect(page.locator("#key-input")).to_have_value("")
    page.select_option("#key-preset", "openai")  # each provider's key comes back
    expect(page.locator("#key-input")).to_have_value(KEY)
    page.select_option("#key-preset", "demo")
    expect(page.locator("#key-input")).to_have_value(DEMO_CODE)
    assert json.loads(_stored(page)["session"])["keys"] == {"openai": KEY, "demo": DEMO_CODE}

    page.click(".read-vision")
    expect(page.locator(".page-result").nth(1).locator(".method")).to_have_text(
        "Method: Vision model · Model: gpt-5-nano"
    )
    assert len(reads) == 1
    headers = reads[0].all_headers()
    assert headers["x-model-preset"] == "demo"
    assert headers["x-demo-code"] == DEMO_CODE
    assert "x-model-key" not in headers
    assert all(KEY not in value for value in headers.values())


def test_stored_keys_come_back_per_provider_after_a_reload(live_server, page):
    _capabilities(page, demo_available=True)
    page.goto(live_server + "/")
    page.select_option("#key-preset", "openrouter")
    page.fill("#key-input", KEY)
    page.select_option("#key-preset", "demo")
    page.fill("#key-input", DEMO_CODE)
    page.select_option("#key-preset", "openrouter")

    page.reload()
    expect(page.locator("#key-preset")).to_have_value("openrouter")
    expect(page.locator("#key-input")).to_have_value(KEY)
    page.select_option("#key-preset", "demo")
    expect(page.locator("#key-input")).to_have_value(DEMO_CODE)


@pytest.mark.parametrize("remember", [False, True])
def test_clear_removes_the_key_from_storage_and_the_field(live_server, page, remember):
    _capabilities(page)
    page.goto(live_server + "/")
    page.fill("#key-input", KEY)
    if remember:
        page.check("#key-remember")
    assert _stored(page) != {"session": None, "local": None}

    page.click("#key-clear")

    assert _stored(page) == {"session": None, "local": None}
    expect(page.locator("#key-input")).to_have_value("")
    expect(page.locator("#key-remember")).not_to_be_checked()
    expect(page.locator("#key-input")).to_be_focused()
    expect(page.locator("#status")).to_have_text("Key cleared from this browser.")
    page.reload()
    expect(page.locator("#key-input")).to_have_value("")


def test_a_marked_page_says_why_and_the_markdown_matches_the_api(live_server, page, fresh_jobs):
    _marked_result(page, live_server)

    cards = page.locator(".page-result")
    expect(cards.nth(0).locator(".read-vision")).to_have_count(0)
    marked = cards.nth(1)
    expect(marked.locator(".needs-vision")).to_have_text(f"Needs a vision model: {REASON}")
    expect(marked.locator(".read-vision")).to_have_text("Read with a vision model")
    assert page.locator("#result").text_content() == render_markdown(_marked_doc())


def test_read_without_a_key_focuses_the_key_field_and_sends_nothing(live_server, page, fresh_jobs):
    _marked_result(page, live_server)
    reads = _vision_route(page, lambda route: route.fulfill(json=_vision_page()))
    expect(page.locator("#key-input")).to_be_visible()  # the panel is always open

    page.click(".read-vision")

    expect(page.locator("#key-input")).to_be_focused()
    expect(page.locator("#status")).to_have_text(
        "Enter an API key, then press Read with a vision model again."
    )
    assert reads == []


def test_the_key_leaves_the_page_only_in_the_header_of_the_vision_read(
    live_server, page, fresh_jobs
):
    log = []
    page.on("request", lambda request: log.append(request))
    _marked_result(page, live_server)
    reads = _vision_route(page, lambda route: route.fulfill(json=_vision_page()))
    page.fill("#key-input", KEY)

    page.click(".read-vision")
    expect(page.locator(".page-result").nth(1).locator(".method")).to_have_text(
        "Method: Vision model · Model: gpt-5-nano"
    )
    page.wait_for_load_state("networkidle")

    assert len(reads) == 1
    read = reads[0]
    assert read.method == "POST"
    assert re.search(r"/v1/jobs/[\w-]+/pages/2/vision$", read.url)
    headers = read.all_headers()
    assert headers["x-model-preset"] == "openai"
    assert headers["x-model-key"] == KEY
    assert "x-demo-code" not in headers
    assert not read.post_data_buffer

    # Across the whole network log, the key is in that one header and nowhere else: no
    # URL, no body, no other header of any request.
    carrying = []
    for request in log:
        places = [request.url.encode(), request.post_data_buffer or b""]
        places += [
            f"{k}: {v}".encode() for k, v in request.all_headers().items() if k != "x-model-key"
        ]
        if any(KEY.encode() in place for place in places):
            carrying.append(request.url)
    assert carrying == []
    assert [r.url for r in log if "x-model-key" in r.all_headers()] == [read.url]


def test_a_demo_code_is_sent_as_x_demo_code_with_the_demo_preset(live_server, page, fresh_jobs):
    _marked_result(page, live_server, demo_available=True)
    reads = _vision_route(page, lambda route: route.fulfill(json=_vision_page("demo-vision")))
    page.click(".read-vision")  # no code yet: the panel opens
    expect(page.locator("#status")).to_have_text(
        "Enter a demo code, then press Read with a vision model again."
    )
    page.fill("#key-input", DEMO_CODE)

    page.click(".read-vision")
    expect(page.locator(".page-result").nth(1).locator(".method")).to_have_text(
        "Method: Vision model · Model: demo-vision"
    )
    headers = reads[0].all_headers()
    assert headers["x-model-preset"] == "demo"
    assert headers["x-demo-code"] == DEMO_CODE
    assert "x-model-key" not in headers


@pytest.mark.parametrize("fmt", ["markdown", "json"])
def test_the_button_reads_the_page_and_shows_its_method_and_model(
    live_server, page, fmt, fresh_jobs
):
    _marked_result(page, live_server, fmt=fmt)
    _vision_route(page, lambda route: route.fulfill(json=_vision_page()))
    page.fill("#key-input", KEY)

    page.click(".read-vision")

    card = page.locator(".page-result").nth(1)
    expect(card.locator(".method")).to_have_text("Method: Vision model · Model: gpt-5-nano")
    expect(card.locator(".text")).to_have_text(VISION_TEXT)
    expect(card.locator(".needs-vision")).to_have_count(0)
    expect(card.locator(".read-vision")).to_have_count(0)
    expect(card.locator("h3")).to_be_focused()
    expect(page.locator("#status")).to_have_text(
        "Page 2 read. Method: Vision model · Model: gpt-5-nano."
    )
    expect(page.locator(".page-result").nth(0).locator(".text")).to_have_text(PAGE_ONE)

    doc = _marked_doc()
    doc.pages[1] = Page(
        number=2, status="ok", method=Method.VISION, model="gpt-5-nano", text=VISION_TEXT
    )
    shown = page.locator("#result").text_content()
    if fmt == "json":
        assert json.loads(shown) == json.loads(render_json(doc))
    else:
        assert shown == render_markdown(doc)
    with page.expect_download() as info:
        page.click("#download-json")
    assert json.load(open(info.value.path(), encoding="utf-8")) == json.loads(render_json(doc))


def test_find_covers_the_page_a_vision_read_replaced(live_server, page, fresh_jobs):
    _marked_result(page, live_server)
    _vision_route(page, lambda route: route.fulfill(json=_vision_page()))
    page.fill("#find-input", "vision model read")
    expect(page.locator("#find-count")).to_have_text("No matches")
    page.fill("#key-input", KEY)

    page.click(".read-vision")

    expect(page.locator("#find-count")).to_have_text("1 of 2")  # the card and the output
    expect(page.locator(".page-result").nth(1).locator("mark.find-match")).to_have_count(1)


def test_a_provider_error_is_shown_and_the_page_can_be_tried_again(live_server, page, fresh_jobs):
    _marked_result(page, live_server)
    error = {
        "error": {
            "code": "vision_failed",
            "message": "the provider did not accept the key",
            "request_id": "req-1",
        }
    }
    answers = [
        lambda r: r.fulfill(status=502, json=error),
        lambda r: r.fulfill(json=_vision_page()),
    ]
    reads = _vision_route(page, lambda route: answers[len(reads) - 1](route))
    page.fill("#key-input", KEY)

    page.click(".read-vision")
    expect(page.locator("#status")).to_have_text(
        "the provider did not accept the key (Request ID: req-1)"
    )
    expect(page.locator("#status")).to_have_class(re.compile("error"))
    card = page.locator(".page-result").nth(1)
    expect(card.locator(".needs-vision")).to_be_visible()
    expect(card.locator(".read-vision")).to_be_enabled()

    card.locator(".read-vision").click()
    expect(card.locator(".method")).to_have_text("Method: Vision model · Model: gpt-5-nano")
    assert len(reads) == 2


def test_the_button_is_disabled_while_its_page_is_read(live_server, page, fresh_jobs):
    _marked_result(page, live_server)
    held = []
    _vision_route(page, held.append)
    page.fill("#key-input", KEY)

    page.click(".read-vision")
    expect(page.locator(".read-vision")).to_be_disabled()
    expect(page.locator("#status")).to_have_text("Reading page 2 with a vision model…")
    held[0].fulfill(json=_vision_page())
    expect(page.locator(".read-vision")).to_have_count(0)


def test_a_read_that_ends_after_a_new_job_started_changes_nothing(live_server, page, fresh_jobs):
    _marked_result(page, live_server)
    held = []
    _vision_route(page, held.append)
    page.fill("#key-input", KEY)
    page.click(".read-vision")
    expect(page.locator(".read-vision")).to_be_disabled()

    page.select_option("#method", "text_layer")
    page.click("#submit")
    _done(page)
    held[0].fulfill(json=_vision_page())
    page.wait_for_timeout(200)

    expect(page.locator(".page-result .method").nth(1)).to_have_text("Method: Text layer")
    assert VISION_TEXT not in page.locator("#result").text_content()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_key_panel_and_read_button_take_a_focus_ring_and_meet_wcag_aa(
    live_server, page, scheme, fresh_jobs
):
    page.emulate_media(color_scheme=scheme)
    _marked_result(page, live_server, notice=NOTICE, demo_available=True)

    seen = page.evaluate(_CONTRAST, "select, #key-input")
    whats = {s["what"] for s in seen}
    assert {"notice", "needs-vision", "secondary read-vision", "key-preset", "key-input"} <= whats
    low = [s for s in seen if s["ratio"] < 4.5]
    assert low == [], low

    page.locator("#main-content").focus()  # the panel comes first in main
    for selector in ("#key-preset", "#key-input", "#key-remember", "#key-clear", ".read-vision"):
        for _ in range(30):
            page.keyboard.press("Tab")
            if page.evaluate("(s) => document.activeElement.matches(s)", selector):
                break
        else:
            raise AssertionError(f"{selector} is not reachable with Tab")
        style = page.evaluate(
            "() => { const s = getComputedStyle(document.activeElement);"
            " return [s.outlineStyle, parseFloat(s.outlineWidth)]; }"
        )
        assert style[0] not in ("none", "auto") and style[1] >= 2, (selector, style)


@pytest.mark.parametrize("width", [375, 320])
def test_the_notice_panel_and_marked_page_fit_at_phone_width(live_server, page, width, fresh_jobs):
    page.set_viewport_size({"width": width, "height": 800})
    _marked_result(page, live_server, notice=NOTICE + " " + "x" * 200, demo_available=True)

    widths = page.evaluate(_WIDTHS)
    assert widths[0] <= widths[1] == width
    for selector in ("#notice", "#key-preset", "#key-input", "#key-clear", ".read-vision"):
        box = page.locator(selector).bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, selector
