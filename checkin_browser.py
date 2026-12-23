# checkin_browser.py — 使用真实浏览器(Playwright)完成 GLaDOS 签到
# 前端会自动处理 challenge + proof + Cloudflare Turnstile
import os
import re
import sys
import datetime
import time
from playwright.sync_api import sync_playwright

BASE = "https://glados.cloud"
CHECKIN_PAGE = f"{BASE}/console/checkin"
HEADLESS = os.getenv("HEADLESS", "0") == "1"


def parse_cookies(cookie_str):
    cookies = []
    for chunk in cookie_str.split(";"):
        chunk = chunk.strip()
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        cookies.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".glados.cloud",
            "path": "/",
            "secure": True,
            "httpOnly": False,
        })
    return cookies


def translate_result(data):
    code = data.get("code")
    message = data.get("message", "")
    if code == 0:
        if "Checkin! Got" in message:
            points = message.split("Got ")[1].split(" Points")[0]
            return f"签到成功，获得 {points} 积分 🎉"
        return f"签到成功: {message or data} 🎉"
    if message == "Checkin Repeats! Please Try Tomorrow":
        return "重复签到，请明天再试 🔁"
    if message == "Please Try Tomorrow":
        return "签到失败，请明天再试 🤖"
    return f"签到失败 (code={code}): {message or data} ❓"


def _dump_turnstile_debug(page):
    """打印所有 frame 及可能的复选框元素，用于定位选择器问题"""
    print("[debug] frame 结构:")
    for f in page.frames:
        print(f"  frame: {f.url[:100]}")
        try:
            inputs = f.locator("input").all()
            for inp in inputs[:5]:
                try:
                    t = inp.get_attribute("type")
                    cls = inp.get_attribute("class") or ""
                    vis = inp.is_visible()
                    print(f"    input type={t} class={cls[:30]} visible={vis}")
                except Exception:
                    pass
        except Exception:
            pass
    # CSS 选择器视角: 与 page.frames 对比, 排查选择器失配
    try:
        n = page.locator("iframe[src*='challenges.cloudflare.com']").count()
        print(f"[debug] turnstile iframe CSS 匹配数: {n}")
        allsrc = page.locator("iframe").evaluate_all(
            "els => els.map(e => (e.src || '(no-src)').slice(0, 90))")
        for s in allsrc:
            print(f"  iframe src: {s}")
    except Exception as e:
        print(f"[debug] iframe 枚举异常: {type(e).__name__}: {str(e)[:80]}")
    try:
        page.screenshot(path="debug-turnstile-state.png")
        print("[debug] 已保存 debug-turnstile-state.png")
    except Exception:
        pass


def _throttled_log(key, msg, interval=30):
    """节流打印, 避免刷屏"""
    now = time.time()
    if now - _throttled_log.state.get(key, 0) >= interval:
        _throttled_log.state[key] = now
        print(msg, flush=True)


_throttled_log.state = {}


TS_BRIGHT_THRESHOLD = 120  # 交互态 widget 亮像素(>170)远超加载态


def widget_looks_interactive(page, box):
    """截图裁剪 widget 区域统计亮像素(min(r,g,b)>170)。
    交互态(复选框边框+验证文字)约 1000+, 加载/错误态趋近于 0。
    截图失败返回 -1。"""
    try:
        from PIL import Image
        import io
        png = page.screenshot(full_page=False)
        img = Image.open(io.BytesIO(png)).convert("RGB")
        px = img.load()
        x0, y0 = int(box["x"]), int(box["y"])
        x1, y1 = x0 + int(box["width"]), y0 + int(box["height"])
        bright = 0
        for y in range(max(0, y0), min(img.height, y1)):
            for x in range(max(0, x0), min(img.width, x1)):
                r, g, b = px[x, y]
                if r > 170 and g > 170 and b > 170:
                    bright += 1
        return bright
    except Exception:
        return -1


RETRY_BUTTON_RE = re.compile(r"^\s*(retry|重试)\s*$", re.I)


def click_retry_button(page):
    """GLaDOS 在 widget 加载失败时显示 Retry/重试 按钮, 点击重置验证组件"""
    try:
        loc = page.get_by_role("button", name=RETRY_BUTTON_RE)
        if loc.count() > 0:
            b = loc.first
            if b.is_visible():
                b.click(timeout=3000)
                return True
    except Exception:
        pass
    return False


def _verification_error_snippet(page):
    """提取页面中与验证失败相关的可见文本, 用于判别错误类型"""
    try:
        txt = page.locator("body").inner_text()
        lines = [l.strip() for l in txt.splitlines()
                 if re.search(r"verif|验证|human|fail|load|block|retry|重试",
                              l, re.I)]
        return " | ".join(lines[:4])[:200]
    except Exception:
        return ""


def drive_turnstile(page, budget_s):
    """轮询驱动 Turnstile。

    观测: GLaDOS 前端在 widget 挂载 ~15s 后未拿到令牌就会显示
    'Human verification failed to load' + Retry (疑似前端超时)。
    GitHub runner IP 的 pow 需要 90-240s, 远超该超时。
    策略: 不主动点复选框(早点点崩), 出错就 Retry 让 pow 跨挂载累计,
    存活超过 18s 的挂载说明 pow 已完成, 此时才点复选框。"""
    t0 = time.time()
    next_retry_scan = t0 + 5
    mount_time = None
    clicked = False
    while time.time() - t0 < budget_s:
        now = time.time()
        box = find_turnstile_box(page)
        if box is not None and mount_time is None:
            mount_time = now
            print(f"[debug] widget 已挂载 ({box['width']:.0f}x"
                  f"{box['height']:.0f})", flush=True)
        if now >= next_retry_scan:
            next_retry_scan = now + 3
            if click_retry_button(page):
                snippet = _verification_error_snippet(page)
                print(f"[debug] 验证出错, 已 Retry 重置"
                      f"{' | ' + snippet if snippet else ''}", flush=True)
                mount_time = None
                clicked = False
                continue
        if (not clicked and mount_time is not None
                and now - mount_time > 18):
            # 挂载已存活>18s (pow 完成), 尝试点复选框;
            # box 探测会抖动, 故点击时不依赖外层 box
            box2 = box if box is not None else find_turnstile_box(page)
            if box2 is not None:
                bright = widget_looks_interactive(page, box2)
                if bright >= TS_BRIGHT_THRESHOLD:
                    page.mouse.click(box2["x"] + 28,
                                     box2["y"] + box2["height"] / 2,
                                     delay=80)
                    print(f"[debug] 挂载存活>18s, 已点击复选框 "
                          f"(bright={bright})", flush=True)
                    clicked = True
        page.wait_for_timeout(1000)
    return clicked


def find_turnstile_box(page):
    """返回可见 turnstile widget 的几何框 (CSS 或 frame_element 两条路径),
    未找到/隐藏返回 None。"""
    try:
        locs = page.locator("iframe[src*='challenges.cloudflare.com']")
        n = locs.count()
        for i in range(n):
            try:
                fr = locs.nth(i)
                info = fr.evaluate(
                    "e => { const r = e.getBoundingClientRect();"
                    " return {x:r.x, y:r.y, w:r.width, h:r.height,"
                    "         shown: !!e.offsetParent && r.width > 0"
                    "                && r.height > 0}; }")
                if info["shown"] and 100 <= info["w"] <= 700 \
                        and 40 <= info["h"] <= 500:
                    return {"x": info["x"], "y": info["y"],
                            "width": info["w"], "height": info["h"]}
            except Exception:
                continue
    except Exception:
        pass
    for fr in page.frames:
        if "challenges.cloudflare.com" not in fr.url:
            continue
        try:
            el = fr.frame_element()
            box = el.bounding_box() if el else None
            if box and 100 <= box["width"] <= 700 \
                    and 40 <= box["height"] <= 500:
                return box
        except Exception:
            continue
    return None


def click_turnstile_by_iframe(page):
    """点击 Cloudflare Turnstile widget 左侧复选框。返回是否点击成功。
    新版 GLaDOS 把 widget 挂在 (可能 closed) shadow DOM 里:
    CSS 选择器完全看不到 iframe, 但 page.frames 能看到。
    路径1: CSS 选择器 + JS 几何 (普通挂载)
    路径2: page.frames + frame_element (shadow DOM 挂载, CDP getFrameOwner)"""
    dbg = []
    n = 0
    locs = None
    try:
        locs = page.locator("iframe[src*='challenges.cloudflare.com']")
        n = locs.count()
    except Exception as e:
        dbg.append(f"css_err:{type(e).__name__}")
    if n and n > 0:
        for i in range(n):
            try:
                fr = locs.nth(i)
                info = fr.evaluate(
                    "e => { const r = e.getBoundingClientRect();"
                    " return {x:r.x, y:r.y, w:r.width, h:r.height,"
                    "         shown: !!e.offsetParent && r.width > 0"
                    "                && r.height > 0}; }")
                dbg.append(f"css[{i}]{info['w']:.0f}x{info['h']:.0f}"
                           f"{'shown' if info['shown'] else 'hidden'}")
                if not info["shown"]:
                    continue
                bw, bh = info["w"], info["h"]
                if 100 <= bw <= 700 and 40 <= bh <= 500:
                    try:
                        fr.scroll_into_view_if_needed(timeout=3000)
                        info = fr.evaluate(
                            "e => { const r = e.getBoundingClientRect();"
                            " return {x:r.x, y:r.y, w:r.width, h:r.height}; }")
                        bw, bh = info["w"], info["h"]
                    except Exception:
                        pass
                    bright = widget_looks_interactive(
                        page, {"x": info["x"], "y": info["y"],
                               "width": bw, "height": bh})
                    dbg.append(f"bright={bright}")
                    if bright < TS_BRIGHT_THRESHOLD:
                        continue
                    page.mouse.click(info["x"] + 28, info["y"] + bh / 2,
                                     delay=80)
                    print(f"[debug] 已按 CSS-iframe 边界点击 Turnstile 复选框 "
                          f"({int(bw)}x{int(bh)}, bright={bright})", flush=True)
                    return True
            except Exception as e:
                dbg.append(f"css[{i}]{type(e).__name__}")
    # 路径2: 经 page.frames + frame_element (shadow DOM 内的 iframe 只能这样拿)
    for fr in page.frames:
        if "challenges.cloudflare.com" not in fr.url:
            continue
        try:
            el = fr.frame_element()
            box = el.bounding_box() if el else None
            dbg.append(f"fe={box['width']:.0f}x{box['height']:.0f}"
                       if box else "fe=None")
            if box and 100 <= box["width"] <= 700 and 40 <= box["height"] <= 500:
                bright = widget_looks_interactive(page, box)
                dbg.append(f"bright={bright}")
                if bright < TS_BRIGHT_THRESHOLD:
                    continue
                page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2,
                                 delay=80)
                print(f"[debug] 已按 frame_element 点击 Turnstile 复选框 "
                      f"({int(box['width'])}x{int(box['height'])}, "
                      f"bright={bright})", flush=True)
                return True
        except Exception as e:
            dbg.append(f"fe_err:{type(e).__name__}:{str(e)[:50]}")
    if n == 0:
        try:
            allsrc = page.locator("iframe").evaluate_all(
                "els => els.map(e => (e.src || '(no-src)').slice(0, 60))")
        except Exception as e:
            allsrc = [f"err:{type(e).__name__}"]
        dbg.append(f"all_iframe={allsrc}")
        dbg.append(f"frames={[f.url[:60] for f in page.frames]}")
    _throttled_log("ts_diag", f"[debug] turnstile 点击诊断: {'; '.join(dbg)}")
    return False


CHECKIN_BUTTON_RES = [
    re.compile(r"^\s*(签到|簽到)\s*$", re.I),
    re.compile(r"check[\s-]?in|punch|verification required|验证|打卡", re.I),
]


def find_checkin_button(page):
    """查找签到/验证按钮。GLaDOS 2025-11 改版后 Points 页按钮为
    \"Verification required\", 验证通过后可能变为签到/打卡文案。"""
    for rx in CHECKIN_BUTTON_RES:
        try:
            loc = page.get_by_role("button", name=rx)
            if loc.count() > 0:
                return loc.first
        except Exception:
            pass
    try:
        loc = page.locator(
            "button:has-text('签到'), button:has-text('Checkin'), "
            "button:has-text('Verification required'), button:has-text('验证')"
        )
        if loc.count() > 0:
            return loc.first
    except Exception:
        pass
    return None


def click_turnstile_checkbox(page, timeout_s=25):
    """轮询点击 Turnstile 复选框(像素门控, 见 click_turnstile_by_iframe)"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if click_turnstile_by_iframe(page):
            return True
        page.wait_for_timeout(1000)
    return False


def checkin_one(email, cookie, user_agent):
    print(f"\n===== 账号 {email} =====")
    challenge_info = {}
    checkin_results = []
    page_errors = []

    try:
        from playwright_stealth import Stealth
        _pw_cm = Stealth().use_sync(sync_playwright())
        print("[debug] stealth 反检测已启用")
    except Exception as e:
        print(f"[debug] stealth 不可用: {e}")
        _pw_cm = sync_playwright()
    with _pw_cm as p:
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
        browser = None
        try:
            # 真实 Chrome 指纹一致性最好, Cloudflare 通过率远高于裸 Chromium
            browser = p.chromium.launch(
                headless=HEADLESS, channel="chrome", args=launch_args)
            print("[debug] 浏览器: Google Chrome (真实指纹)")
        except Exception as e:
            print(f"[debug] Chrome 不可用 ({type(e).__name__}), 回退 Chromium")
        if browser is None:
            browser = p.chromium.launch(headless=HEADLESS, args=launch_args)
            print("[debug] 浏览器: Playwright Chromium")
        # 默认使用真实 UA (与平台一致); GLADOS_UA 仅作显式覆盖
        context = browser.new_context(
            user_agent=user_agent or None,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1366, "height": 900},
        )
        context.add_cookies(parse_cookies(cookie))
        page = context.new_page()

        def on_response(response):
            url = response.url
            if ("/api/user/checkin/challenge" in url
                    or "/api/user/punch/challenge" in url):
                try:
                    challenge_info.update(response.json())
                except Exception:
                    pass
            elif (("/api/user/checkin" in url or "/api/user/punch" in url)
                  and "challenge" not in url):
                try:
                    checkin_results.append(response.json())
                except Exception:
                    checkin_results.append({"_http": response.status})

        def on_request(request):
            url = request.url
            if (("/api/user/checkin" in url or "/api/user/punch" in url)
                    and "challenge" not in url):
                try:
                    import json as _json
                    body = _json.loads(request.post_data or "{}")
                    # 脱敏: 只显示令牌前 8 位
                    if body.get("turnstile"):
                        body["turnstile"] = body["turnstile"][:8] + "..."
                    print(f"[debug] checkin 请求体: {body}")
                except Exception:
                    print(f"[debug] checkin 请求体无法解析: {request.post_data!r}")
            if "challenges.cloudflare.com" in url:
                print(f"[debug] turnstile 相关请求: {url[:100]}")

        page.on("response", on_response)
        page.on("request", on_request)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        try:
            page.goto(CHECKIN_PAGE, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(8000)  # 等待前端加载挑战与 widget 初始化
        except Exception as e:
            print(f"打开签到页面失败: {e}")
            page.screenshot(path=f"debug-{email}.png", full_page=True)
            browser.close()
            return f"<b>{email}</b>: 打开页面失败 ❌"

        ts_needed = bool(challenge_info.get("turnstile"))
        if challenge_info:
            print(f"[debug] challenge code={challenge_info.get('code')}, "
                  f"turnstile={'需要' if ts_needed else '不需要'}")
        if not ts_needed:
            # 新版前端可能不再调用旧 challenge 接口; 直接探测页面上的 widget
            try:
                if page.locator(
                        "iframe[src*='challenges.cloudflare.com']").count() > 0:
                    ts_needed = True
                    print("[debug] challenge 接口未捕获, "
                          "但页面存在 Turnstile widget, 按需要验证处理")
            except Exception:
                pass
        if ts_needed:
            # 该 IP 被判为高风险时, Cloudflare 需要交互验证。
            # 前台 pow 约 90-240s 后 widget 才进入交互态; 挑战 nonce ttl=300s。
            # 预算 240s: 大部分时间花在等 widget 就绪。
            # 像素门控: 交互态才点击, 过早点击会把 widget 点崩(报加载失败)。
            print("[debug] 驱动 Turnstile 验证 (最多240s)...")
            if drive_turnstile(page, budget_s=240):
                print("[debug] 复选框已点击，等待令牌验证完成 (15s)...")
                page.wait_for_timeout(15000)
            else:
                print("[debug] 240s 内未点到复选框，将直接点击签到")
                _dump_turnstile_debug(page)

        # 找签到/验证按钮 (新版 Points 页为 "Verification required")
        btn = None
        for attempt in range(6):
            btn = find_checkin_button(page)
            if btn is not None:
                break
            page.wait_for_timeout(3000)
        if btn is None:
            print("未找到签到按钮，可能是 cookie 失效或页面结构变化")
            print(f"[debug] 页面标题: {page.title()}")
            _dump_turnstile_debug(page)
            page.screenshot(path=f"debug-{email}.png", full_page=True)
            browser.close()
            return f"<b>{email}</b>: 未找到签到按钮（cookie 可能失效）❌"

        try:
            btn.scroll_into_view_if_needed(timeout=5000)
        except Exception:
            pass

        # 主点击: 优先常规点击, is_enabled=False 时也用裸鼠标点击兜底
        clicked_text = None
        for attempt in range(6):
            try:
                if btn.count() > 0 and btn.is_visible():
                    txt = (btn.inner_text() or "").strip()
                    if btn.is_enabled():
                        btn.click(timeout=10000)
                    else:
                        box = btn.bounding_box()
                        if not box or box["width"] == 0:
                            raise RuntimeError("no box")
                        page.mouse.click(box["x"] + box["width"] / 2,
                                         box["y"] + box["height"] / 2,
                                         delay=80)
                    clicked_text = txt
                    print(f"[debug] 已点击按钮: {txt[:40]!r}")
                    break
            except Exception:
                pass
            page.wait_for_timeout(5000)
        if clicked_text is None:
            print("[warn] 签到按钮持续不可点击，可能今日已完成或验证未通过，"
                  "继续等待 API 结果")

        # 等待签到 API 返回; 期间持续 Retry 重置(让 pow 累计) + 按钮周期补点。
        deadline = time.time() + 200
        next_btn_click = 0
        next_retry_scan = time.time() + 5
        while time.time() < deadline and not checkin_results:
            now = time.time()
            if now >= next_retry_scan:
                next_retry_scan = now + 5
                if click_retry_button(page):
                    print("[debug] 等待中: 验证出错, 已 Retry 重置", flush=True)
            if now >= next_btn_click:
                next_btn_click = now + 20
                try:
                    b2 = find_checkin_button(page)
                    if b2 is not None and b2.is_visible():
                        box = b2.bounding_box()
                        if box and box["width"] > 0:
                            txt = (b2.inner_text() or "").strip()
                            page.mouse.click(
                                box["x"] + box["width"] / 2,
                                box["y"] + box["height"] / 2, delay=80)
                            if txt != clicked_text:
                                print(f"[debug] 等待中点击按钮({txt[:40]!r})")
                                clicked_text = txt
                except Exception:
                    pass
            page.wait_for_timeout(500)

        # 多等一会儿让结算消息渲染
        page.wait_for_timeout(2000)
        if not checkin_results:
            print("[warn] 90 秒内未捕获到签到 API 响应")
            print(f"[debug] 页面可见文本: {page.locator('body').inner_text()[:500]}")
        # 每次都截图，便于排查 Turnstile 状态
        try:
            page.screenshot(path=f"debug-{email}.png", full_page=True)
            print("[debug] 已保存截图 debug-" + email + ".png")
        except Exception as e:
            print(f"[debug] 截图失败: {e}")

        browser.close()

    if checkin_results:
        result = translate_result(checkin_results[-1])
    else:
        result = "未获取到签到结果（可能被 Turnstile 拦截） ❌"
    print(f"结果: {result}")
    return f"<b>{email}</b>: {result}"


def send_telegram(messages, bot_token, chat_id):
    if not bot_token or not chat_id:
        print("未配置 Telegram，跳过通知")
        return
    import requests
    beijing = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    text = (f"🕒 当前时间: {beijing.strftime('%Y-%m-%d %H:%M')}\n\n"
            "🔔 GLaDOS 浏览器签到结果:\n" + "\n".join(messages))
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        r.raise_for_status()
        print("Telegram 通知发送成功")
    except Exception as e:
        print(f"发送 Telegram 消息失败: {e}")


def main():
    accounts = []
    i = 1
    while True:
        email = os.getenv(f"GLADOS_EMAIL_{i}")
        cookie = os.getenv(f"GLADOS_COOKIE_{i}")
        if not email or not cookie:
            break
        accounts.append((email, cookie))
        i += 1

    if not accounts:
        print("未找到账号信息，请检查环境变量")
        return

    user_agent = os.getenv("GLADOS_UA") or None  # 默认在浏览器启动后按 macOS 构造
    retry_markers = ("Automated check-in", "Cloudflare verification failed",
                     "未获取到签到结果", "点击签到按钮失败", "打开页面失败",
                     "未找到签到按钮")
    results = []
    for email, cookie in accounts:
        r = checkin_one(email, cookie, user_agent)
        if any(m in r for m in retry_markers):
            print(f"[warn] {email} 首次尝试失败，30 秒后重试一次...")
            time.sleep(30)
            r = checkin_one(email, cookie, user_agent)
        results.append(r)

    send_telegram(results, os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID"))

    # 任一账号失败则以非零码退出, 让 workflow 显示失败, 避免静默漏签
    failed = [r for r in results
              if any(m in r for m in ("❌", "🤖", "❓"))]
    if failed:
        print(f"共 {len(failed)}/{len(results)} 个账号签到失败")
        sys.exit(1)


if __name__ == "__main__":
    main()
