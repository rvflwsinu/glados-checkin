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


def build_macos_ua(browser_version):
    """用真实浏览器版本构造 macOS Chrome UA，与登录设备保持一致"""
    major = browser_version.split(".")[0]
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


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


def find_white_widget_box(page):
    """截图并寻找 Turnstile 白底 widget 框 (暗色页面中唯一大块白色区域)。
    返回 (cx, cy) 复选框中心点(页面CSS坐标) 或 None。"""
    try:
        from PIL import Image
        import io
        png = page.screenshot(full_page=False)
        img = Image.open(io.BytesIO(png)).convert("RGB")
        w, h = img.size
        px = img.load()
        # 白色掩码 (widget 背景 ~ #fafafa)
        mask = set()
        step = 2  # 降采样加速
        for y in range(0, h, step):
            for x in range(0, w, step):
                r, g, b = px[x, y]
                # widget 背景 ~ #fafafa; "Done for today" 按钮偏灰(<=236), 排除
                if r > 240 and g > 240 and b > 238:
                    mask.add((x // step, y // step))
        if not mask:
            return None
        # 最大连通块 (4连通 BFS)
        best = None
        seen = set()
        for p in list(mask):
            if p in seen:
                continue
            stack = [p]
            seen.add(p)
            comp = []
            while stack:
                c = stack.pop()
                comp.append(c)
                cx, cy = c
                for n in ((cx+1, cy), (cx-1, cy), (cx, cy+1), (cx, cy-1)):
                    if n in mask and n not in seen:
                        seen.add(n)
                        stack.append(n)
            if best is None or len(comp) > len(best):
                best = comp
        xs = [c[0] for c in best]
        ys = [c[1] for c in best]
        bw = (max(xs) - min(xs) + 1) * step
        bh = (max(ys) - min(ys) + 1) * step
        # Turnstile 交互框约 300x65; 放宽以覆盖收起态
        if 120 <= bw <= 450 and 35 <= bh <= 120:
            x0, y0 = min(xs) * step, min(ys) * step
            print(f"[debug] CV定位到 widget 白框 {bw}x{bh} @({x0},{y0})", flush=True)
            return x0 + 26, y0 + bh / 2
        if not hasattr(find_white_widget_box, "_last_warn") or \
                time.time() - find_white_widget_box._last_warn > 20:
            find_white_widget_box._last_warn = time.time()
            print(f"[debug] CV最大白块 {bw}x{bh} 不符合 widget 尺寸", flush=True)
    except Exception as e:
        print(f"[debug] CV定位异常: {e}", flush=True)
    return None


def _throttled_log(key, msg, interval=30):
    """节流打印, 避免刷屏"""
    now = time.time()
    if now - _throttled_log.state.get(key, 0) >= interval:
        _throttled_log.state[key] = now
        print(msg, flush=True)


_throttled_log.state = {}


def click_turnstile_by_iframe(page):
    """在页面 DOM 中查找 Cloudflare Turnstile widget 的 iframe，
    按其边界框点击左侧复选框位置。返回是否点击成功。
    新版 Points 页 widget 为暗色主题, CV 白块检测永远找不到;
    widget iframe 在前台 pow 跑完 (~150s) 后才挂载, 需耐心等待。
    用 JS 读取几何信息: offsetParent 能识别 aria-hidden/零尺寸等隐藏方式。"""
    dbg = []
    try:
        locs = page.locator("iframe[src*='challenges.cloudflare.com']")
        n = locs.count()
    except Exception as e:
        _throttled_log("ts_loc_err",
                       f"[debug] turnstile iframe locator 异常: "
                       f"{type(e).__name__}: {str(e)[:100]}")
        return False
    if n == 0:
        try:
            allsrc = page.locator("iframe").evaluate_all(
                "els => els.map(e => (e.src || '(no-src)').slice(0, 80))")
        except Exception as e:
            allsrc = [f"err:{type(e).__name__}"]
        _throttled_log("ts_no_iframe",
                       f"[debug] 无 turnstile iframe; 页面现有 iframe: {allsrc}")
        return False
    for i in range(n):
        try:
            fr = locs.nth(i)
            info = fr.evaluate(
                "e => { const r = e.getBoundingClientRect();"
                " return {x:r.x, y:r.y, w:r.width, h:r.height,"
                "         shown: !!e.offsetParent && r.width > 0"
                "                && r.height > 0}; }")
            dbg.append(f"[{i}]{info['w']:.0f}x{info['h']:.0f}"
                       f"@({info['x']:.0f},{info['y']:.0f})"
                       f"{'shown' if info['shown'] else 'hidden'}")
            if not info["shown"]:
                continue
            bw, bh = info["w"], info["h"]
            # widget 常见 ~300x65, managed challenge 面板可能更大
            if 100 <= bw <= 700 and 40 <= bh <= 500:
                try:
                    fr.scroll_into_view_if_needed(timeout=3000)
                    info = fr.evaluate(
                        "e => { const r = e.getBoundingClientRect();"
                        " return {x:r.x, y:r.y, w:r.width, h:r.height}; }")
                    bw, bh = info["w"], info["h"]
                except Exception:
                    pass
                page.mouse.click(info["x"] + 28, info["y"] + bh / 2, delay=80)
                print(f"[debug] 已按 iframe 边界点击 Turnstile 复选框 "
                      f"({int(bw)}x{int(bh)})", flush=True)
                return True
        except Exception as e:
            dbg.append(f"[{i}]{type(e).__name__}:{str(e)[:40]}")
            continue
    # 策略2: 经 page.frames + frame_element 点击 (与 CSS 选择器互备)
    for fr in page.frames:
        if "challenges.cloudflare.com" not in fr.url:
            continue
        try:
            el = fr.frame_element()
            box = el.bounding_box()
            dbg.append(f"frame_el:{box['width']:.0f}x{box['height']:.0f}"
                       if box else "frame_el:None")
            if box and box["width"] >= 100 and box["height"] >= 40:
                page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2,
                                 delay=80)
                print(f"[debug] 已按 frame_element 点击 Turnstile 复选框 "
                      f"({int(box['width'])}x{int(box['height'])})", flush=True)
                return True
        except Exception as e:
            dbg.append(f"frame_el_err:{type(e).__name__}")
    if dbg:
        _throttled_log("ts_iframe_diag",
                       f"[debug] turnstile iframe 诊断: {'; '.join(dbg)}")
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
    """检测 Turnstile 交互式复选框并点击。返回是否点击成功。
    策略: 1) 主页 DOM 中 widget iframe 边界框坐标点击(最可靠)
          2) CV 定位白色 widget 框坐标点击
          3) 在嵌套 iframe 中找 input[type=checkbox]"""
    deadline = time.time() + timeout_s
    clicked = False
    while time.time() < deadline and not clicked:
        # 策略1: widget iframe 边界框定位
        if click_turnstile_by_iframe(page):
            clicked = True
            break
        # 策略2: CV 坐标定位
        pt = find_white_widget_box(page)
        if pt:
            page.mouse.click(pt[0], pt[1], delay=80)
            print("[debug] 已按CV坐标点击 Turnstile 复选框", flush=True)
            clicked = True
            break
        # 策略2: 元素定位
        for frame in page.frames:
            if "challenges.cloudflare.com" not in frame.url:
                continue
            try:
                box = frame.locator("input[type='checkbox']").first
                if box.count() > 0 and box.is_visible() and box.is_enabled():
                    box.click(timeout=3000)
                    print("[debug] 已点击 Turnstile 复选框(元素定位)", flush=True)
                    clicked = True
                    break
            except Exception:
                pass
        if clicked:
            break
        page.wait_for_timeout(1000)
    return clicked


def checkin_one(email, cookie, user_agent):
    print(f"\n===== 账号 {email} =====")
    challenge_info = {}
    checkin_results = []
    page_errors = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            user_agent=user_agent or build_macos_ua(browser.version),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1366, "height": 900},
        )
        # 隐藏 webdriver 标记, 并统一平台指纹与登录设备 (Mac) 一致
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            "Object.defineProperty(navigator, 'platform', {get: () => 'MacIntel'});"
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
            page.wait_for_timeout(4000)  # 等待前端加载挑战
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
        # 预点击一次按钮: 新版前端可能由此渲染/弹出 Turnstile widget。
        # 用裸鼠标坐标点击, 绕过 Playwright actionability 检查
        # (部分 UI 库用 aria-disabled 而非 disabled, is_enabled 不可靠)
        try:
            box = btn.bounding_box()
            if box and box["width"] > 0:
                page.mouse.click(box["x"] + box["width"] / 2,
                                 box["y"] + box["height"] / 2, delay=80)
                print("[debug] 已预点击验证按钮，等待 Turnstile 渲染 (3s)...")
                page.wait_for_timeout(3000)
        except Exception:
            pass
        if not ts_needed:
            # 预点击后 widget 可能刚渲染, 重新探测
            try:
                if page.locator(
                        "iframe[src*='challenges.cloudflare.com']").count() > 0:
                    ts_needed = True
                    print("[debug] 预点击后检测到 Turnstile widget, "
                          "按需要验证处理")
            except Exception:
                pass

        if ts_needed:
            # 该 IP 被判为高风险时, Cloudflare 需要交互验证。
            # 前台 pow 约 150s 后 widget 才挂载; 挑战 nonce ttl=300s。
            # 预算 240s: 大部分时间花在等 widget 挂载。
            print("[debug] 等待 Turnstile 复选框出现(最多240s)...")
            t0 = time.time()
            if click_turnstile_checkbox(page, timeout_s=240):
                print(f"[debug] 复选框于 {int(time.time()-t0)}s 时出现，"
                      "等待令牌验证完成 (15s)...")
                page.wait_for_timeout(15000)
            else:
                print("[debug] 240s 内复选框未出现，将直接点击签到")
                _dump_turnstile_debug(page)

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

        # 等待签到 API 返回；期间若出现 Turnstile 复选框则立即点击。
        # 前端在需要交互时最多等待 90s 才提交。
        # 验证通过后按钮文字/状态可能变化，检测到变化时补充点击。
        deadline = time.time() + 100
        ts_clicked = not ts_needed
        next_btn_scan = time.time() + 8
        clicked_after_ts = False
        while time.time() < deadline and not checkin_results:
            if not ts_clicked:
                if click_turnstile_checkbox(page, timeout_s=3):
                    ts_clicked = True
            if time.time() >= next_btn_scan:
                next_btn_scan = time.time() + 8
                try:
                    b2 = find_checkin_button(page)
                    if b2 is not None and b2.is_visible():
                        txt = (b2.inner_text() or "").strip()
                        need_click = (txt and txt != clicked_text) or \
                            (ts_clicked and not clicked_after_ts)
                        if need_click:
                            box = b2.bounding_box()
                            if box and box["width"] > 0:
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2, delay=80)
                                if txt != clicked_text:
                                    print(f"[debug] 按钮文字变化，补充点击: "
                                          f"{txt[:40]!r}")
                                else:
                                    clicked_after_ts = True
                                    print(f"[debug] 验证通过后补充点击: "
                                          f"{txt[:40]!r}")
                                clicked_text = txt
                except Exception:
                    pass
            page.wait_for_timeout(500)
        if not ts_clicked:
            print("[debug] 等待期间未点击到 Turnstile 复选框")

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
