"""离线运行真实全屏页面，用 Chromium 的 IME 接口模拟选词，不连接远端。"""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check_recovery(page, session, sent):
    def lose_end(commit=None):
        # 只拦截一次结束事件，浏览器照常完成选词或取消，模拟页面漏收事件。
        page.evaluate("""window.addEventListener('compositionend',
            e => e.stopImmediatePropagation(), { capture: true, once: true })""")
        session.send("Input.imeSetComposition", dict(text="pin", selectionStart=3, selectionEnd=3))
        if commit:
            session.send("Input.insertText", {"text": commit})
        else:
            session.send("Input.imeSetComposition", dict(text="", selectionStart=0, selectionEnd=0))

    def toggle():
        page.evaluate("document.getElementById('vnc-fs-kb').click()")

    # 自动模式下取消选词，紧接着按方向键也必须恢复。
    lose_end()
    page.keyboard.press("ArrowLeft")
    assert page.evaluate("keys.slice(-2).map(k => k[1])") == ["ArrowLeft", "ArrowLeft"]
    toggle()
    # 键盘锁定时的短暂失焦，应自动恢复且不需要再点开关。
    page.evaluate("document.activeElement.blur()")
    page.wait_for_function("document.activeElement.id === 'vnc-kb'", timeout=1000)
    lose_end()
    page.keyboard.type("abc")
    page.wait_for_timeout(250)
    assert sent == ["你好", "abc"], sent
    assert page.evaluate("document.getElementById('vnc-fs-kb').classList.contains('on')")
    # 只有 input、没有 keydown 时也能恢复。
    lose_end()
    session.send("Input.insertText", {"text": "新"})
    page.wait_for_timeout(250)
    assert sent == ["你好", "abc", "新"], sent
    lose_end("拼")
    page.keyboard.press("Enter")
    page.wait_for_timeout(250)
    assert sent == ["你好", "abc", "新", "拼"], sent
    assert page.evaluate("keys.slice(-2).map(k => k[1])") == ["Enter", "Enter"]
    session.send("Input.imeSetComposition", dict(text="cao", selectionStart=3, selectionEnd=3))
    toggle()
    page.wait_for_timeout(250)
    assert sent == ["你好", "abc", "新", "拼"], sent
    page.mouse.click(400, 350)
    assert page.evaluate("document.activeElement.id") == "vnc-kb"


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
        # 触屏设备外接键盘: 关闭剪贴板面板后不应残留焦点阻塞外接键盘
        page.evaluate("document.getElementById('vnc-clipbtn').click(); document.getElementById('clip-text').focus()")
        page.evaluate("document.getElementById('clip-close').click()")
        assert page.evaluate(focus) != "clip-text"
        page.keyboard.type("ls")
        page.wait_for_timeout(200)
        assert sent == ["ls"], sent
        # 无编辑焦点时本机中文输入法按键: Enter 直接放行, 字符键自动接管焦点到 #vnc-kb
        page.evaluate("""() => {
          const evEnter = new KeyboardEvent('keydown', { key: 'Process', code: 'Enter', bubbles: true, cancelable: true });
          Object.defineProperty(evEnter, 'keyCode', { value: 229 });
          window.dispatchEvent(evEnter);
        }""")
        assert page.evaluate("keys.slice(-2).map(k => k[1])") == ["Enter", "Enter"]
        page.evaluate("""() => {
          const evA = new KeyboardEvent('keydown', { key: 'Process', code: 'KeyA', bubbles: true, cancelable: true });
          Object.defineProperty(evA, 'keyCode', { value: 229 });
          window.dispatchEvent(evA);
        }""")
        assert page.evaluate(focus) == "vnc-kb"
        # 触屏设备外接键盘下漏收 compositionend 也应立即由下次非组合输入恢复
        session = page.context.new_cdp_session(page)
        page.evaluate("""window.addEventListener('compositionend',
            e => e.stopImmediatePropagation(), { capture: true, once: true })""")
        session.send("Input.imeSetComposition", dict(text="pin", selectionStart=3, selectionEnd=3))
        session.send("Input.imeSetComposition", dict(text="", selectionStart=0, selectionEnd=0))
        page.keyboard.type("ok")
        page.wait_for_timeout(200)
        assert sent == ["ls", "ok"], sent
    else:
        assert page.evaluate(focus) == "vnc-kb"
        session = page.context.new_cdp_session(page)
        session.send("Input.imeSetComposition", dict(text="nihao", selectionStart=5, selectionEnd=5))
        # 模拟选词期间的方向键，以及浏览器仍用 229 标记的边界事件。
        page.evaluate("""() => {
          const kb = document.activeElement;
          kb.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', isComposing: true}));
          kb.dispatchEvent(new KeyboardEvent('keydown', {key: 'Process', keyCode: 229}));
          kb.dispatchEvent(new InputEvent('input', {inputType: 'insertCompositionText'}));
        }""")
        page.wait_for_timeout(4250)
        assert page.evaluate("keys.length") == 0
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
        check_recovery(page, session, sent)
        session.send("Input.imeSetComposition", dict(text="pin", selectionStart=3, selectionEnd=3))
        page.evaluate("dropConnection()")
        assert page.evaluate(focus) != "vnc-kb"
        page.evaluate("restoreConnection()")
        assert page.evaluate(focus) == "vnc-kb"
        session.send("Input.imeSetComposition", dict(text="yin", selectionStart=3, selectionEnd=3))
        page.evaluate("document.getElementById('vnc-fs-exit').click()")
        page.wait_for_timeout(250)
        assert sent == ["你好", "abc", "新", "拼"], sent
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
