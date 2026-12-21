"""离线运行真实全屏页面，用 Chromium 的 IME 接口模拟选词，不连接远端。"""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check(browser, touch):
    page = browser.new_page(has_touch=touch)
    errors, sent = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(path=ROOT / "templates/vnc.html")
        if path == "/static/vnc.js":
            src = (ROOT / path[1:]).read_text()
            # 只替换连接和画面几何信息，保留真实的 DOM、鼠标、键盘和发送队列。
            src = src.replace("function connect(force) {", """function connect(force) {
              window.keys = [];
              window.dropConnection = () => { connected = false; desktopIme.release(); };
              window.restoreConnection = () => { connected = true; desktopIme.focus(); };
              rfb = {sendKey: (...args) => keys.push(args)};
              streamCli = {sendButton() {}, sendMove() {}};
              connected = streamMode = true;
              canvasRect = () => $('screen-wrap').getBoundingClientRect();
              $('vnc-overlay').style.display = 'none';
              return;
            """)
            return route.fulfill(body=src, content_type="text/javascript")
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / path[1:])
        if path == "/api/type":
            sent.append(route.request.post_data_json["text"])
        route.fulfill(json={"ok": True})

    page.route("**/*", serve)
    page.goto("http://localhost/")
    page.wait_for_function("window.keys !== undefined", timeout=5000)
    page.click("#vnc-fs")
    page.wait_for_selector("body.vnc-fs")
    focus = "document.activeElement.id"
    if touch:
        assert page.evaluate(focus) != "vnc-kb"
    else:
        assert page.evaluate(focus) == "vnc-kb"
        session = page.context.new_cdp_session(page)
        session.send("Input.imeSetComposition", dict(text="nihao", selectionStart=5, selectionEnd=5))
        page.wait_for_timeout(4250)
        assert not sent, sent
        session.send("Input.insertText", {"text": "你好"})
        page.wait_for_timeout(250)
        assert sent == ["你好"], sent
        page.keyboard.press("Control+a")
        assert page.evaluate("keys.map(k => k[1])") == ["ControlLeft", "KeyA", "KeyA", "ControlLeft"]
        page.evaluate("document.getElementById('vnc-clipbtn').click()")
        assert page.evaluate(focus) != "vnc-kb"
        page.evaluate("document.getElementById('clip-close').click()")
        assert page.evaluate(focus) == "vnc-kb"
        page.evaluate("document.getElementById('vnc-setbtn').click()")
        assert page.evaluate(focus) != "vnc-kb"
        page.evaluate("document.getElementById('set-close').click()")
        assert page.evaluate(focus) == "vnc-kb"
        page.evaluate("document.activeElement.blur()")
        page.mouse.click(400, 350)
        assert page.evaluate(focus) == "vnc-kb"
        page.keyboard.type("abc")
        page.wait_for_timeout(250)
        assert sent == ["你好", "abc"], sent
        session.send("Input.imeSetComposition", dict(text="pin", selectionStart=3, selectionEnd=3))
        page.evaluate("dropConnection()")
        assert page.evaluate(focus) != "vnc-kb"
        page.evaluate("restoreConnection()")
        assert page.evaluate(focus) == "vnc-kb"
        session.send("Input.imeSetComposition", dict(text="yin", selectionStart=3, selectionEnd=3))
        page.evaluate("document.getElementById('vnc-fs-exit').click()")
        page.wait_for_timeout(250)
        assert sent == ["你好", "abc"], sent
        assert page.evaluate(focus) != "vnc-kb"
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        check(browser, False)
        check(browser, True)
        browser.close()
    print("PASS desktop IME and touch fullscreen")
