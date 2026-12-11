"""Independent browser session. No ChatGPT APIs or model calls."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl, urlparse

from .core import RuntimeLock
from .core import Store, validate

CREATOR = "https://creator.xiaohongshu.com"
PUBLISH = CREATOR + "/publish/publish?target=image"


@contextmanager
def browser_session(directory):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("请先安装浏览器能力：pip install -e '.[browser]'") from None
    profile = Path(directory).resolve() / "browser-profile"
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    with RuntimeLock(profile), sync_playwright() as runtime:
        context = runtime.chromium.launch_persistent_context(
            str(profile), channel=os.getenv("XHS_BROWSER_CHANNEL", "chrome"),
            headless=False, viewport={"width": 1440, "height": 1000},
            accept_downloads=False,
        )
        context.set_default_timeout(15000)
        try:
            yield context, context.pages[0] if context.pages else context.new_page()
        except BaseException:
            try:
                current = context.pages[-1]
                if "/login" not in urlparse(current.url).path:
                    diagnostics(current, Path(directory) / "last-error", "page")
            except Exception:
                pass
            raise
        finally:
            context.close()


def authenticated(page):
    return (urlparse(page.url).hostname == "creator.xiaohongshu.com"
            and "/login" not in urlparse(page.url).path
            and page.get_by_text("笔记管理", exact=True).count() > 0)


def login(directory, timeout=300):
    with browser_session(directory) as (_, page):
        page.goto(PUBLISH, wait_until="domcontentloaded")
        print("独立Chrome已打开。请在此窗口完成小红书登录；程序不会读取短信验证码。", flush=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if authenticated(page):
                print(json.dumps({"status": "authenticated", "profile": str(Path(directory).resolve() / "browser-profile")}, ensure_ascii=False), flush=True)
                return
            page.wait_for_timeout(500)
        raise RuntimeError("登录等待超时；可重新运行login，浏览器资料目录保持不变")


def diagnostics(page, directory, stage):
    """Save only the current business page, never cookies or authorization headers."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(directory / (stage + ".png")), full_page=True)
    (directory / (stage + ".txt")).write_text(page.locator("body").inner_text(), encoding="utf-8")


def visible_one(locator, label):
    visible = [item for item in locator.all() if item.is_visible()]
    if len(visible) != 1:
        raise RuntimeError(f"{label}需要唯一可见控件，实际为{len(visible)}")
    return visible[0]


def click_text(page, text):
    visible_one(page.get_by_text(text, exact=True), text).click()


PRIMARY_ACTION = r"""async bytes => {
  const bitmap=await createImageBitmap(new Blob([new Uint8Array(bytes)],{type:'image/png'}));
  const w=bitmap.width,h=bitmap.height,canvas=new OffscreenCanvas(w,h);
  const ctx=canvas.getContext('2d');ctx.drawImage(bitmap,0,0);
  const pixels=ctx.getImageData(0,0,w,h).data,seen=new Uint8Array(w*h),regions=[];
  const red=i=>pixels[i*4]>180&&pixels[i*4+1]<130&&pixels[i*4+2]<150
    &&pixels[i*4]>pixels[i*4+1]*1.5;
  for(let seed=0;seed<w*h;seed++){
    if(seen[seed]||!red(seed))continue;
    const queue=[seed];seen[seed]=1;let n=0,x0=w,y0=h,x1=0,y1=0;
    while(queue.length){const i=queue.pop(),x=i%w,y=Math.floor(i/w);n++;
      x0=Math.min(x0,x);x1=Math.max(x1,x);y0=Math.min(y0,y);y1=Math.max(y1,y);
      const neighbors=[];if(x)neighbors.push(i-1);if(x+1<w)neighbors.push(i+1);
      if(y)neighbors.push(i-w);if(y+1<h)neighbors.push(i+w);
      for(const j of neighbors)if(!seen[j]&&red(j)){seen[j]=1;queue.push(j);}
    }
    if(n>1000)regions.push({n,x0,y0,x1,y1});
  }
  if(regions.length!==1)throw Error('原生组件中无法唯一识别主操作');
  const r=regions[0],rw=r.x1-r.x0+1,rh=r.y1-r.y0+1;
  if(rw<80||rw>350||rh<24||rh>100||r.n/(rw*rh)<0.45)
    throw Error('主操作形状与预期不符');
  return {x:(r.x0+r.x1)/2,y:(r.y0+r.y1)/2,width:w,height:h,region:r};
}"""


def primary_action(page, host):
    """Locate the single rendered primary action inside a public component host.

    This uses local pixel classification, not an LLM, fixed screen coordinates,
    shadow-root access, JS event dispatch, or DOM modification.
    """
    for name, value in (("submit-text", "发布"), ("submit-disabled", "false"),
                        ("submit-loading", "false"), ("is-publish", "true")):
        if host.get_attribute(name) != value:
            raise RuntimeError("原生发布控件的公开状态未就绪")
    bounds = host.bounding_box()
    if not bounds or not 30 <= bounds["height"] <= 150:
        raise RuntimeError("发布控件布局异常")
    point = page.evaluate(PRIMARY_ACTION, list(host.screenshot(type="png")))
    return {"x": point["x"] * bounds["width"] / point["width"],
            "y": point["y"] * bounds["height"] / point["height"]}, point


def require_login(page):
    if not authenticated(page):
        raise RuntimeError("独立浏览器尚未登录，请先运行 xhs-demo login")


def log_step(stage, **details):
    print(json.dumps({"stage": stage, **details}, ensure_ascii=False), flush=True)


def check_account(page, expected):
    require_login(page)
    if not expected or page.get_by_text(expected, exact=True).count() == 0:
        raise RuntimeError("页面账号与 --account-name 不符，停止操作")


def management(page):
    # This URL was observed from the site's own 笔记管理 navigation.
    page.goto(CREATOR + "/new/note-manager", wait_until="domcontentloaded")
    page.get_by_placeholder("搜索已发布的笔记", exact=True).wait_for()


def search_note(page, title):
    management(page)
    # Inspect the all-notes list, including notes awaiting review. The site's
    # search field explicitly searches published notes only.
    page.wait_for_function("""() => {
      const text = document.body.innerText;
      return document.querySelector('.note-card') || text.includes('暂无笔记');
    }""")
    text = page.locator("body").inner_text()
    total_match = re.search(r"全部\s*(\d+)", text)
    if not total_match:
        raise RuntimeError("未读到笔记总数，无法确认查询覆盖范围")
    total = int(total_match[1])
    for _ in range(10):
        count = page.locator(".note-card").count()
        if count >= total:
            break
        page.mouse.wheel(0, 1200)
        try:
            page.wait_for_function("n => document.querySelectorAll('.note-card').length > n", arg=count, timeout=5000)
        except Exception:
            raise RuntimeError("笔记列表未完整加载，停止发布或核验") from None
    else:
        raise RuntimeError("笔记列表超出本轮扫描范围，停止发布")
    return page.locator(".note-card__title").filter(has_text=re.compile("^" + re.escape(title) + "$"))


def click_edit(page, card):
    # These icon-only controls expose their labels through visible hover text.
    # Select by the observed label, never by an action's ordinal position.
    tooltip = page.locator(".d-popover-tooltip").filter(has_text=re.compile("^编辑$"))
    actions = card.locator(".note-card__action-btn:not(.note-card__action-btn--disabled):not(.note-card__action-btn--del)")
    for action in actions.all():
        if not action.is_visible():
            continue
        page.mouse.move(0, 0)
        tooltip.wait_for(state="hidden", timeout=3000)
        action.hover()
        try:
            tooltip.wait_for(state="visible", timeout=1500)
        except Exception:
            continue
        visible_one(tooltip, "编辑提示")
        action.click()
        return
    raise RuntimeError("未找到带有编辑提示的作品入口")


def require_verdict(verdict, previous_note_id=None):
    if (not isinstance(verdict, dict) or verdict.get("verified") is not True
            or not isinstance(verdict.get("note_id"), str) or not verdict["note_id"].strip()):
        raise RuntimeError("核验未提供明确成功结论和作品ID")
    if previous_note_id and verdict["note_id"] != previous_note_id:
        raise RuntimeError("核验作品ID与已有回执不一致")


class NativePublisher:
    def __init__(self, page, account_name, evidence_dir):
        self.page, self.account_name = page, account_name
        self.evidence_dir = Path(evidence_dir)

    def prepare(self, task):
        page, content = self.page, task["content"]
        if task["type"] != "publish" or content["format"] != "text":
            raise ValueError("本轮独立发布Demo只接受原生文字任务")
        if not content.get("title", "").strip() or not content.get("body", "").strip():
            raise ValueError("固定文案需要完整标题和正文")
        if content.get("tags") or content.get("ai_generated"):
            raise ValueError("固定文案Demo暂不处理话题或AI内容声明")
        page.goto(PUBLISH, wait_until="domcontentloaded")
        page.get_by_role("button", name="文字配图", exact=True).wait_for()
        check_account(page, self.account_name)
        log_step("checking_existing")
        matches = search_note(page, content["title"])
        if matches.count():
            raise RuntimeError("笔记管理已有同名作品，请先使用verify核验，禁止重复发布")
        page.goto(PUBLISH, wait_until="domcontentloaded")
        page.get_by_role("button", name="文字配图", exact=True).click()
        log_step("typing")
        field = page.get_by_role("textbox")
        field.wait_for()
        field.fill(content["body"])
        rendered = page.get_by_role("textbox").all_inner_texts()
        if "".join(rendered).replace("\n", "") != content["body"].replace("\n", ""):
            raise RuntimeError("平台文字分卡后的内容与输入不一致")
        field.press("Tab")
        generate = visible_one(page.get_by_text("生成图片", exact=True), "生成图片")
        # The editor debounces its draft state. Wait for UI acknowledgement,
        # rather than clicking immediately after the contenteditable input event.
        page.wait_for_function("() => document.body.innerText.includes('自动保存于')", timeout=15000)
        for attempt in range(2):
            generate.click()
            try:
                page.wait_for_function("""() => document.body.innerText.includes('图片生成中') ||
                  Array.from(document.querySelectorAll('button')).some(b=>b.innerText.trim()==='下一步')""", timeout=8000)
                break
            except Exception:
                if attempt or not generate.is_visible():
                    raise
                log_step("generation_not_started", retry=1)
        page.get_by_role("button", name="下一步", exact=True).click(timeout=60000)
        title = page.get_by_role("textbox", name="填写标题会有更多赞哦", exact=True)
        title.wait_for(timeout=60000)
        for label in ("我知道了", "关闭新功能引导"):
            tip = page.get_by_role("button", name=label, exact=True)
            if tip.is_visible():
                tip.click()
                break
        title.fill(content["title"])
        editor = page.locator('[contenteditable="true"]')
        body_fields = [item for item in editor.all() if item.is_visible()]
        if len(body_fields) != 1:
            raise RuntimeError("无法唯一定位发布正文")
        if body_fields[0].inner_text().strip() != content["body"].strip():
            raise RuntimeError("发布确认页正文不一致")
        click_text(page, "公开可见")
        click_text(page, "仅自己可见")
        check_account(page, self.account_name)
        if page.get_by_text("仅自己可见", exact=True).count() == 0:
            raise RuntimeError("未确认仅自己可见")
        diagnostics(page, self.evidence_dir, "before-submit")
        host = page.locator("xhs-publish-btn")
        host.screenshot(path=str(self.evidence_dir / "submit-control.png"))
        (self.evidence_dir / "submit-control.json").write_text(json.dumps({
            "bounds": host.bounding_box(), "submit_text": host.get_attribute("submit-text"),
            "save_text": host.get_attribute("save-text"),
            "submit_disabled": host.get_attribute("submit-disabled")}, ensure_ascii=False, indent=2))
        log_step("ready_to_submit", visibility="仅自己可见")

    def submit(self):
        check_account(self.page, self.account_name)
        host = self.page.locator("xhs-publish-btn")
        host.wait_for()
        point, evidence = primary_action(self.page, host)
        (self.evidence_dir / "submit-target.json").write_text(json.dumps(evidence, indent=2))
        # Playwright sends normal pointer input to this bounded public component.
        # No closed DOM is read or changed, and the click is never automatically repeated.
        host.click(position=point, timeout=20000)
        self.page.wait_for_function("""() => {
          const t=document.body.innerText;
          return t.includes('发布成功') || location.pathname.includes('success')
              || location.pathname.includes('note-manager');
        }""", timeout=45000)
        diagnostics(self.page, self.evidence_dir, "after-submit")
        return {"url": self.page.url, "acknowledgement": self.page.locator("body").inner_text()[:1200]}

    def verify(self, task):
        page, expected = self.page, task["content"]
        matches = search_note(page, expected["title"])
        check_account(page, self.account_name)
        try:
            matches.first.wait_for(timeout=30000)
        except Exception:
            diagnostics(page, self.evidence_dir, "verification-not-found")
            raise RuntimeError("笔记管理尚未找到匹配作品；不得据此重新发布") from None
        if matches.count() != 1:
            raise RuntimeError("存在多条同名作品，无法自动核验")
        card = matches.locator("xpath=ancestor::div[contains(concat(' ',normalize-space(@class),' '),' note-card ')][1]")
        if card.count() != 1:
            diagnostics(page, self.evidence_dir, "verification-card")
            raise RuntimeError("找到了作品标题，但无法确定对应作品卡片")
        listing_text = card.inner_text()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        card.screenshot(path=str(self.evidence_dir / "management.png"))
        (self.evidence_dir / "management.txt").write_text(listing_text, encoding="utf-8")
        impression = json.loads(card.get_attribute("data-impression") or "{}")
        note_id = impression.get("noteTarget", {}).get("value", {}).get("noteId")
        private_in_list = "仅自己可见" in listing_text
        links = card.locator("a[href]").evaluate_all("els=>els.map(e=>e.href)")
        click_edit(page, card)
        title = page.get_by_role("textbox", name="填写标题会有更多赞哦", exact=True)
        title.wait_for(timeout=30000)
        body = visible_one(page.locator('[contenteditable="true"]'), "正文").inner_text().strip()
        actual_title = title.input_value()
        private = page.get_by_text("仅自己可见", exact=True).count() > 0
        if actual_title != expected["title"] or body != expected["body"].strip() or not private or not private_in_list:
            raise RuntimeError("平台持久化内容或可见范围与任务不一致")
        query = dict(parse_qsl(urlparse(page.url).query))
        note_id = note_id or query.get("noteId") or query.get("note_id") or query.get("id")
        if not note_id:
            raise RuntimeError("已核对内容，但未取得稳定作品ID，保留待核验")
        diagnostics(page, self.evidence_dir, "verified-content")
        return {"verified": True, "note_id": note_id, "url": links[0] if links else None,
                "edit_url": page.url, "title": actual_title, "body": body,
                "visibility": "仅自己可见", "listing_status": listing_text,
                "platform_status": ("pending_review" if "审核中" in listing_text else
                                    "rejected" if "未通过" in listing_text else "listed"),
                "evidence_dir": str(self.evidence_dir.resolve())}


def publish(directory, task, account_name, execute=False):
    validate(task)
    store = Store(directory)
    event_id = task["event_id"]
    with RuntimeLock(store.directory):
        store.recover()
        store.enqueue(task, execute=execute)
        previous = store.get(event_id)
        if previous["status"] != "queued":
            return previous
        store.claim(event_id)
        evidence = store.directory / "runs" / event_id
        attempted = False
        try:
            with browser_session(directory) as (_, page):
                publisher = NativePublisher(page, account_name, evidence)
                publisher.prepare(task)
                result = {"driver": "independent_playwright", "task": task,
                          "account_name": account_name, "executed": False}
                store.update(event_id, "preview_ready", result)
                if execute:
                    result = {**result, "executed": None}
                    store.update(event_id, "submitting", result)
                    attempted = True
                    log_step("submitting")
                    receipt = publisher.submit()
                    result = {**result, "receipt": receipt, "executed": True}
                    store.update(event_id, "submitted", result)
                    # Reload server-side state in a different tab before verifying.
                    verification_page = page.context.new_page()
                    verifier = NativePublisher(verification_page, account_name, evidence)
                    log_step("verifying")
                    verdict = verifier.verify(task)
                    require_verdict(verdict)
                    store.update(event_id, "verified", {**result, **verdict})
        except Exception as error:
            store.update(event_id, "unknown" if attempted else "blocked", error=str(error)[:1000])
        return store.get(event_id)


def verify(directory, event_id, account_name):
    store = Store(directory)
    with RuntimeLock(store.directory):
        record = store.get(event_id)
        if record is None:
            raise ValueError("没有这个任务")
        with store.connect() as db:
            envelope = json.loads(db.execute("SELECT payload FROM tasks WHERE event_id=?", (event_id,)).fetchone()[0])
        task = envelope["task"]
        with browser_session(directory) as (_, page):
            result = NativePublisher(page, account_name, store.directory / "runs" / event_id).verify(task)
        require_verdict(result, (record["result"] or {}).get("note_id"))
        store.update(event_id, "verified", {**(record["result"] or {}), **result})
        return store.get(event_id)
