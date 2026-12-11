# -*- coding: utf-8 -*-
"""深圳初中道法 · 时政晨报 每日自动生成

流程：
1. 抓取当日新闻候选（国家：中新网滚动 RSS；深圳：深圳新闻网要闻）
2. 调大模型挑选 3 条国家 + 3 条深圳最贴合初中道法考点的新闻
3. 抓取选中新闻正文，交大模型写摘要、素养标签、教材单元、每日三题
4. 严格校验后写入 data/latest.json、data/archive/<日期>.json，并更新 data/history.json

环境变量：
  DEEPSEEK_API_KEY  必填，大模型密钥
  LLM_BASE_URL      默认 https://api.deepseek.com
  LLM_MODEL         默认 deepseek-chat
  BRIEF_TODAY       可选，覆盖"今天"的日期（YYYY-MM-DD），用于补跑
"""
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
ARCHIVE = os.path.join(DATA, "archive")
CST = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

LLM_BASE = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")
API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()

SZTAG = ("深圳", "鹏城", "前海", "河套", "龙岗", "南山", "福田", "罗湖", "宝安",
         "龙华", "坪山", "光明区", "盐田", "大鹏", "深汕", "深圳地铁", "深圳大学")
BAD_WORDS = ("组图", "图集", "视频", "直播", "海报", "H5", "专题", "招聘", "广告")


# ---------------------------------------------------------------- 基础工具
def log(*a):
    print(*a, flush=True)


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
            enc = (r.headers.get_content_charset() or "").lower()
    except Exception as e:
        # 少数站点证书链异常，降级重试一次
        log("  [warn] %s -> %s，降级重试" % (url, type(e).__name__))
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
            enc = (r.headers.get_content_charset() or "").lower()
    for e in (enc, "utf-8", "gb18030"):
        if not e:
            continue
        try:
            return raw.decode(e)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


def strip_tags(s):
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
          .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'"))
    return re.sub(r"\s+", " ", s).strip()


def norm_title(t):
    return re.sub(r"[\s“”‘’\"'《》·、，。！？：；—\-|]", "", t)


# ---------------------------------------------------------------- 抓取层
def fetch_chinanews():
    """中新网滚动 RSS：国家要闻，含标题/链接/摘要/发布时间"""
    url = "https://www.chinanews.com.cn/rss/scroll-news.xml"
    txt = http_get(url)
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", txt, re.S):
        block = m.group(1)

        def pick(tag):
            mm = re.search(r"<%s>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</%s>" % (tag, tag), block, re.S)
            return mm.group(1).strip() if mm else ""

        title = strip_tags(pick("title"))
        link = pick("link")
        desc = strip_tags(pick("description"))
        pub = pick("pubDate")
        if not title or not link.startswith("http"):
            continue
        if any(w in title for w in BAD_WORDS):
            continue
        try:
            dt = datetime.strptime(pub.replace("GMT", "+0000").strip(), "%a, %d %b %Y %H:%M:%S %z")
        except Exception:
            dt = None
        out.append({"title": title, "url": link, "snippet": desc[:180],
                    "source": "中国新闻网", "ts": dt.timestamp() if dt else 0})
    log("  中新网 RSS: %d 条" % len(out))
    return out


def fetch_chinanews_politics():
    """中新网要闻列表：补充时政类稿件"""
    txt = http_get("https://www.chinanews.com.cn/importnews.html")
    out, seen = [], set()
    for m in re.finditer(r'href="(/[a-z]+/2026/\d{2}-\d{2}/\d+\.shtml)"[^>]*>([^<]{10,80})<', txt):
        path, title = m.group(1), strip_tags(m.group(2))
        if not title or path in seen:
            continue
        seen.add(path)
        if any(w in title for w in BAD_WORDS):
            continue
        dm = re.search(r"/(\d{4})/(\d{2})-(\d{2})/", path)
        ts = 0
        if dm:
            try:
                ts = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)),
                              9, 0, tzinfo=CST).timestamp()
            except Exception:
                ts = 0
        out.append({"title": title, "url": "https://www.chinanews.com.cn" + path,
                    "snippet": "", "source": "中国新闻网", "ts": ts})
    log("  中新网要闻列表: %d 条" % len(out))
    return out


def fetch_sz_gov():
    """深圳政府在线 政务动态：最权威的深圳政策/民生口径"""
    out, seen = [], set()
    for page in ("", "index_2.html"):
        url = "http://www.sz.gov.cn/cn/xxgk/zfxxgj/zwdt/" + page
        try:
            txt = http_get(url, timeout=25)
        except Exception as e:
            log("  [warn] 政府在线 %s 失败: %s" % (page or "首页", type(e).__name__))
            continue
        for block in re.findall(r"<li[^>]*>(.*?)</li>", txt, re.S):
            am = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
            dm = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", block)
            if not am or not dm:
                continue
            link, title = am.group(1), strip_tags(am.group(2))
            if len(title) < 8 or link in seen:
                continue
            seen.add(link)
            try:
                ts = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)),
                              9, 0, tzinfo=CST).timestamp()
            except Exception:
                ts = 0
            out.append({"title": title, "url": link, "snippet": "",
                        "source": "深圳政府在线", "ts": ts})
    log("  深圳政府在线: %d 条" % len(out))
    return out


def fetch_sznews():
    """深圳新闻网首页：深圳本地民生要闻，列表页直接带缩略图"""
    txt = http_get("https://www.sznews.com/")
    out = []
    seen = set()
    pat = re.compile(
        r'<a\s+href="(https://www\.sznews\.com/[^"]*?/content/[^"]+)"[^>]*>\s*<h3>(.*?)</h3>',
        re.S)
    # 先建立 链接 -> 缩略图 映射
    img_map = {}
    for m in re.finditer(r'<a[^>]+href="(https://www\.sznews\.com/[^"]*?/content/[^"]+)"[^>]*>(.*?)</a>', txt, re.S):
        im = re.search(r'<img[^>]+src="([^"]+)"', m.group(2))
        if im and m.group(1) not in img_map:
            img_map[m.group(1)] = im.group(1)
    for m in pat.finditer(txt):
        link, title = m.group(1), strip_tags(m.group(2))
        if not title or link in seen:
            continue
        seen.add(link)
        dm = re.search(r"/content/(\d{4})-(\d{2})/(\d{2})/", link)
        ts = 0
        if dm:
            try:
                ts = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)),
                              8, 0, tzinfo=CST).timestamp()
            except Exception:
                ts = 0
        out.append({"title": title, "url": link, "snippet": "",
                    "source": "深圳新闻网", "ts": ts,
                    "image": img_map.get(link, "")})
    log("  深圳新闻网: %d 条（其中带图 %d）" % (len(out), len(img_map)))
    return out


def is_local(title):
    return any(k in title for k in SZTAG)


def collect():
    """汇总候选池，按时间窗口过滤并去重"""
    now = datetime.now(CST)
    since = now - timedelta(hours=34)
    nat_sources = (fetch_chinanews, fetch_chinanews_politics)
    sz_sources = (fetch_sz_gov, fetch_sznews)
    pool_nat, pool_sz = [], []

    for fn in nat_sources:
        try:
            items = fn()
        except Exception as e:
            log("  [warn] %s 抓取失败: %s: %s" % (fn.__name__, type(e).__name__, str(e)[:120]))
            continue
        for it in items:
            if it["ts"] and it["ts"] < since.timestamp():
                continue
            pool_nat.append(it)

    for fn in sz_sources:
        try:
            items = fn()
        except Exception as e:
            log("  [warn] %s 抓取失败: %s: %s" % (fn.__name__, type(e).__name__, str(e)[:120]))
            continue
        for it in items:
            if fn is fetch_sznews and not is_local(it["title"]):
                continue
            if it["ts"] and it["ts"] < since.timestamp():
                continue
            pool_sz.append(it)

    def dedup(items):
        seen, out = set(), []
        for it in items:
            k = norm_title(it["title"])[:24]
            if k in seen:
                continue
            seen.add(k)
            out.append(it)
        return out

    pool_nat = dedup(sorted(pool_nat, key=lambda x: -x["ts"]))
    pool_sz = dedup(sorted(pool_sz, key=lambda x: -x["ts"]))
    log("候选：国家 %d 条 / 深圳 %d 条" % (len(pool_nat), len(pool_sz)))
    return pool_nat, pool_sz


def article_text(url, limit=1600):
    """抓正文纯文本 + 首图（深圳政府在线证书异常，自动降级为 http）"""
    candidates = [url]
    if "sz.gov.cn" in url and url.startswith("https://"):
        candidates.append(url.replace("https://", "http://", 1))
    html = ""
    for u in candidates:
        try:
            html = http_get(u, timeout=20)
            break
        except Exception as e:
            log("  [warn] 正文抓取失败 %s (%s)" % (u[:60], type(e).__name__))
    if not html:
        return "", ""
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    ps = [strip_tags(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", body, re.S)]
    ps = [p for p in ps if len(p) >= 20 and "责任编辑" not in p and "扫二维码" not in p]
    text = "".join(ps)[:limit]
    image = ""
    for m in re.finditer(r'<img[^>]+src="([^"]+)"', body):
        u = m.group(1)
        if not u.startswith("http") or re.search(r"logo|icon|share|qrcode|avatar|blank", u, re.I):
            continue
        image = u.replace("http://", "https://")
        break
    return text, image


# ---------------------------------------------------------------- 大模型层
def llm(messages, max_tokens=6000, temperature=0.6):
    if not API_KEY:
        raise SystemExit("缺少 DEEPSEEK_API_KEY 环境变量，无法生成内容。")
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    data = json.dumps(payload).encode("utf-8")
    last = None
    for attempt in range(3):
        req = urllib.request.Request(LLM_BASE + "/chat/completions", data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer " + API_KEY)
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                body = json.loads(r.read().decode("utf-8"))
            return body["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            last = "HTTP %s %s" % (e.code, detail)
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:200])
        log("  [warn] 大模型调用第 %d 次失败：%s" % (attempt + 1, last))
        time.sleep(4 * (attempt + 1))
    raise SystemExit("大模型调用失败：" + str(last))


def parse_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


SELECT_SYS = """你是深圳初中道德与法治老师，负责每日挑选时政素材。
只输出 JSON，不要任何解释文字。"""

SELECT_TPL = """下面是今天可用的时政新闻候选。

【国家要闻候选】
{nat}

【深圳要闻候选】
{sz}

请各挑 3 条，标准是：真实具体、有明确政策或事件主体、能对接初中道法考点（如生态文明、法治建设、科技创新、文化传承、民生保障、对外开放、国家安全、民族团结等），避免纯娱乐、纯体育、纯广告、标题党。

输出 JSON：
{{"national":[{{"i":序号,"why":"对应考点，10字内"}}],"shenzhen":[{{"i":序号,"why":"对应考点，10字内"}}]}}
序号必须是上面列表中方括号里的数字。"""

TEXTBOOK_TOC = """八年级上册（统编2024年版，2026年秋季用书）
第一单元 走进社会生活
第1课 丰富的社会生活（认识社会生活｜我们都是社会的一员）
第2课 在社会中健康成长（人的社会化｜养成亲社会行为）
第3课 共建网络美好家园（网络改变世界｜营造清朗空间）
第二单元 维护社会秩序
第4课 遵守社会规则（维护秩序靠规则｜遵守规则）
第5课 社会生活讲道德（文明有礼｜诚实守信｜友善待人）
第6课 提升法治素养（树立法治观念｜学会依法办事）
第三单元 勇担社会责任
第7课 追求自由平等（珍视自由｜践行平等）
第8课 维护公平正义（坚守公平｜守护正义）
第9课 积极奉献社会（社会责任我担当｜奉献社会我践行）
第四单元 维护国家利益
第10课 国家利益至上（国家利益高于一切｜捍卫国家利益）
第11课 军强才能国安（党和人民信赖的英雄军队｜全面推进国防和军队现代化）
第12课 树立总体国家安全观（认识国家安全｜维护国家安全）
八年级下册（统编2024年版，2026年春季用书）
第一单元 坚持宪法至上
第1课 治国安邦的总章程（党领导人民制定宪法｜宪法的内容和作用）
第2课 维护宪法权威（依宪治国｜尊崇宪法）
第二单元 理解权利义务
第3课 公民的基本权利和义务（公民基本权利｜公民基本义务）
第4课 依法行使权利和履行义务（权利与义务相统一｜依法行使权利｜依法履行义务）
第三单元 认识国家制度
第5课 我国的政治制度（人民代表大会制度｜中国共产党领导的多党合作和政治协商制度｜民族区域自治制度｜基层群众自治制度）
第6课 我国的基本经济制度（公有制为主体、多种所有制经济共同发展｜按劳分配为主体、多种分配方式并存｜社会主义市场经济体制）
第四单元 走近国家机构
第7课 国家权力机关（国家权力机关的组成和地位｜人民代表大会的职权）
第8课 中华人民共和国主席（国家主席的产生和地位｜国家主席的职权）
第9课 国家行政机关（国家行政机关的性质和职权｜依法行政，建设法治政府）
第10课 中央军事委员会（中央军事委员会的性质和产生｜中央军事委员会的领导体制和职权）
第11课 国家监察机关（国家监察机关的产生和性质｜国家监察机关的职责）
第12课 国家司法机关（人民法院｜人民检察院）
第五单元 建设法治中国
第13课 坚持全面依法治国（全面依法治国的指导思想｜全面依法治国的基本要求）
第14课 以法治推进国家治理现代化（法治与改革相互促进｜法治与德治相得益彰）"""


COMPOSE_SYS = """你是深圳初中道德与法治教师，负责把当天的官方时政新闻改写成课堂晨读材料。
要求：语言平实、准确、适合八年级和九年级学生阅读；所有事实必须来自提供的正文，不得编造数字、人名、政策名称；无法确认的内容宁可不写。
只输出 JSON，不要任何解释文字。"""

COMPOSE_TPL = """今天是 {date}（深圳）。以下是已经挑好的 6 条新闻及其正文（可能不完整）。

{items}

【教材定位清单·必须逐字照抄】下面是现行统编版八年级教材目录（2024年版，八上2026年秋用书、八下2026年春用书）。textbook_unit 只能从这份清单里选单元名、课名、框名，一个字都不能改；严禁使用旧版教材的说法（例如"尊重保障人权""做守法的公民""公民权利"这类旧课名）：

{toc}

定位参考（新闻类型 → 教材落点，框名要对上真正承载该知识点的框）：
- 网络谣言、个人信息泄露、网络诈骗 → 八上·第3课 共建网络美好家园（营造清朗空间）
- 志愿服务、宣讲传承、公益行动 → 八上·第9课 积极奉献社会（奉献社会我践行）
- 公共设施、通勤、公共秩序、文明习惯 → 八上·第1课 丰富的社会生活（认识社会生活）或第4课 遵守社会规则（维护秩序靠规则）
- 诚信经营、文明礼仪、友善互助 → 八上·第5课 社会生活讲道德
- 见义勇为、公平正义、平等机会 → 八上·第7课/第8课
- 英烈纪念、国家主权、军事国防 → 八上·第10课 国家利益至上 / 第11课 军强才能国安
- 国家安全、反间谍、数据安全 → 八上·第12课 树立总体国家安全观
- 立法修法、执法司法、依法办事 → 八下·第13课 坚持全面依法治国 或 八上·第6课 提升法治素养
- 公民维权、权利与义务 → 八下·第3课/第4课
- 人大、政协、基层自治、民族区域自治 → 八下·第5课 我国的政治制度
- 外资外贸、民营经济、分配、市场 → 八下·第6课 我国的基本经济制度
- 政府服务、放管服、政务平台 → 八下·第9课 国家行政机关
- 反腐、监察 → 八下·第11课 国家监察机关

请输出 JSON，结构如下：
{{
 "quick_notes": ["一句话总结国家侧要点", "一句话总结深圳侧要点", "一句话点出今天可考的考点方向"],
 "news": [
  {{"idx":0,"summary":"150-190字，客观陈述事实，讲清主体、举措、意义", "literacy_tag":"从政治认同/道德修养/法治观念/健全人格/责任意识中选1-2个，用、连接", "capability_tag":"从辨识与判断/阐释与论证/探究与建构中选1-2个", "textbook_unit":"八上·第3课 共建网络美好家园（营造清朗空间）｜考向：该框的具体知识点，14字内"}}
 ],
 "questions": [
  {{"type":"choice","news_ref":"从上面标题里原样复制的新闻标题","question":"题干（围绕该则新闻的具体事实设问）","options":["不加ABC序号，直接写内容","...","...","..."],"answer":"B","explanation":"逐项解析，说明每个选项对错原因，120字以上"}},
  {{"type":"material","news_ref":"原样复制的新闻标题","material":"从该则新闻中摘编80-120字材料","question":"设问","reference":["①②③分点作答要点"],"explanation":"命题意图与答题思路"}},
  {{"type":"debate","news_ref":"原样复制的新闻标题","question":"针对该则新闻设计一个有思辨张力的观点或两难情境","reference":["①观点判断②理由③结合材料"],"explanation":"思辨要点"}}
 ]}}

严格注意：
1. news 必须 6 条，idx 依次为 0-5，顺序与国家3条、深圳3条一致。
2. options 数组不要带 "A." 前缀；answer 只能是一个大写字母。
3. 三道题必须分别对应上面 6 条新闻中的 3 条（三条不能重复），news_ref 必须从标题里逐字复制，不得改写；材料和设问要引用该则新闻中的具体人、事、数据或政策名称，不能写成通用题。
4. 全部用中文，不得出现"根据材料""略"这类占位。
5. 教材定位：6 条新闻的 textbook_unit 必须全部来自上面的教材清单，课名逐字照抄（如"八上·第3课 共建网络美好家园（营造清朗空间）｜考向：网络信息保护"）；同一课最多给两条新闻用，尽量分散到不同单元。"""


def build_prompt_items(items):
    lines = []
    for i, it in enumerate(items):
        head = "[%d] %s（来源：%s）\n    链接：%s" % (i, it["title"], it["source"], it["url"])
        if it.get("snippet"):
            head += "\n    摘要：%s" % it["snippet"]
        if it.get("text"):
            head += "\n    正文：%s" % it["text"][:1200]
        lines.append(head)
    return "\n".join(lines)


def clamp_summary(s, hi=200):
    """摘要超过上限时在句末截断，避免卡片被撑破"""
    s = str(s or "").strip()
    if len(s) <= hi:
        return s
    cut = s[:hi]
    p = max(cut.rfind("。"), cut.rfind("！"), cut.rfind("；"))
    if p >= hi * 0.55:
        return cut[:p + 1]
    return cut.rstrip("，、,;") + "。"


def textbook_ok(unit):
    """教材定位是否出自现行八年级目录：课名必须能在目录里找到"""
    unit = str(unit or "")
    if not unit.startswith("八上") and not unit.startswith("八下"):
        return False
    head = unit.split("｜")[0]
    name = re.sub(r"^八[上下]·第\d+课\s*", "", head)
    name = re.split(r"[（(]", name)[0].strip()
    return bool(name) and name in TEXTBOOK_TOC


def match_news(news_list, q):
    """把题目对到具体某条新闻：先按 news_ref 标题匹配，再按三字片段命中数兜底"""
    ref = str(q.get("news_ref") or "").strip()
    body = "".join(str(q.get(k, "")) for k in ("question", "material", "explanation"))
    if ref:
        for i, n in enumerate(news_list):
            t = n.get("title", "").strip()
            if t and (ref == t or ref in t or t in ref):
                return i + 1
    clean = lambda s: re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or ""))
    b = clean(body)
    best, best_i = 0, 0
    for i, n in enumerate(news_list):
        t = clean(n.get("title", ""))
        score = sum(1 for j in range(len(t) - 2) if t[j:j + 3] in b)
        if score > best:
            best, best_i = score, i + 1
    return best_i


def _shares_title(title, body):
    """题目正文里是否出现该新闻标题的至少一个三字片段，用于判断题目是否扣住当天新闻"""
    clean = lambda s: re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or ""))
    t, b = clean(title), clean(body)
    if len(t) < 3:
        return False
    return any(t[i:i + 3] in b for i in range(len(t) - 2))


def anchor_count(brief):
    news = (brief.get("national") or []) + (brief.get("shenzhen") or [])
    n = 0
    for q in brief.get("questions") or []:
        idx = q.get("news_index") or 0
        if not isinstance(idx, int) or not (1 <= idx <= len(news)):
            continue
        body = str(q.get("question", "")) + str(q.get("material", "")) + str(q.get("explanation", ""))
        if _shares_title(news[idx - 1].get("title", ""), body):
            n += 1
    return n


def make_brief(pool_nat, pool_sz, date_str):
    # 第一轮：只给标题让模型挑
    nat_list = "\n".join("[%d] %s" % (i, it["title"]) for i, it in enumerate(pool_nat[:40]))
    sz_list = "\n".join("[%d] %s" % (i, it["title"]) for i, it in enumerate(pool_sz[:30]))
    raw = llm([
        {"role": "system", "content": SELECT_SYS},
        {"role": "user", "content": SELECT_TPL.format(nat=nat_list, sz=sz_list)},
    ], max_tokens=1200, temperature=0.3)
    sel = parse_json(raw)

    def take(pool, picks, need=3):
        chosen, used = [], set()
        for p in picks or []:
            i = p.get("i") if isinstance(p, dict) else p
            try:
                i = int(i)
            except Exception:
                continue
            if 0 <= i < len(pool) and i not in used:
                used.add(i)
                chosen.append(pool[i])
            if len(chosen) >= need:
                break
        # 不足则按顺序补位
        for i, it in enumerate(pool):
            if len(chosen) >= need:
                break
            if i not in used and it not in chosen:
                chosen.append(it)
        return chosen[:need]

    nat = take(pool_nat, sel.get("national"))
    sz = take(pool_sz, sel.get("shenzhen"))
    if len(nat) < 2 or len(sz) < 2:
        raise SystemExit("候选新闻不足（国家 %d 条 / 深圳 %d 条），本次跳过。" % (len(nat), len(sz)))
    items = nat + sz

    # 补正文
    for it in items:
        if not it.get("text"):
            txt, img = article_text(it["url"])
            it["text"] = txt
            if img and not it.get("image"):
                it["image"] = img
        log("  · %s（正文 %d 字）" % (it["title"][:34], len(it.get("text", ""))))

    prompt_items = build_prompt_items(items)

    def compose(note=""):
        raw2 = llm([
            {"role": "system", "content": COMPOSE_SYS},
            {"role": "user", "content": COMPOSE_TPL.format(date=date_str, items=prompt_items, toc=TEXTBOOK_TOC) + note},
        ], max_tokens=7000, temperature=0.6)
        return parse_json(raw2)

    def assemble(composed):
        news = composed.get("news") or []
        if len(news) < 6:
            raise SystemExit("模型返回新闻条目不足（%d），本次跳过。" % len(news))

        def pack(src_it, n):
            return {
                "title": src_it["title"],
                "source": src_it["source"],
                "summary": clamp_summary(n.get("summary")),
                "image_url": (src_it.get("image") or "").replace("http://", "https://"),
                "source_url": src_it["url"],
                "literacy_tag": (n.get("literacy_tag") or "").strip(),
                "textbook_unit": (n.get("textbook_unit") or "").strip(),
                "capability_tag": (n.get("capability_tag") or "").strip(),
            }

        qs = []
        nat_news = [pack(items[i], news[i]) for i in range(len(nat))]
        sz_news = [pack(items[i], news[i]) for i in range(len(nat), len(nat) + len(sz))]
        news_all = (nat_news + sz_news)
        bad = [n["textbook_unit"] for n in news_all if not textbook_ok(n["textbook_unit"])]
        if bad:
            log("  [warn] 教材定位未对上现行目录：%s" % "；".join(bad)[:120])
        for q in composed.get("questions") or []:
            q = dict(q)
            q["news_index"] = match_news(news_all, q)
            q.pop("news_ref", None)
            qs.append(q)

        return {
            "brief_date": date_str,
            "title": "%s年%s月%s日深圳初中道法时政晨报" % tuple(
                [date_str[0:4], str(int(date_str[5:7])), str(int(date_str[8:10]))]),
            "national": nat_news,
            "shenzhen": sz_news,
            "quick_notes": [str(x).strip() for x in (composed.get("quick_notes") or [])][:3],
            "questions": qs,
        }

    brief = assemble(compose())
    if anchor_count(brief) < 2:
        log("  题目与当日新闻关联不足（%d/3），重试一次" % anchor_count(brief))
        retry_note = ("\n\n上一版题目过于笼统。请重写三道题，让每道题都直接引用某则新闻里的"
                      "具体单位、人物、数据或政策名称，并准确填写 news_index（1-6）。")
        try:
            alt = assemble(compose(retry_note))
            if anchor_count(alt) >= anchor_count(brief):
                brief = alt
        except SystemExit as e:
            log("  重试失败，沿用第一版：%s" % e)
    log("  题目与新闻锚定：%d/3 道" % anchor_count(brief))
    return brief


# ---------------------------------------------------------------- 校验
def validate(b):
    errs = []
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", b.get("brief_date", "")):
        errs.append("brief_date 格式错误")
    for sec in ("national", "shenzhen"):
        arr = b.get(sec) or []
        if len(arr) < 2:
            errs.append("%s 少于 2 条" % sec)
        for i, n in enumerate(arr):
            for k in ("title", "summary", "source", "source_url", "literacy_tag",
                      "textbook_unit", "capability_tag"):
                if not str(n.get(k, "")).strip():
                    errs.append("%s[%d].%s 为空" % (sec, i, k))
            if len(str(n.get("summary", ""))) < 40:
                errs.append("%s[%d].summary 过短" % (sec, i))
            if not str(n.get("source_url", "")).startswith("http"):
                errs.append("%s[%d].source_url 非法" % (sec, i))
    qs = b.get("questions") or []
    if len(qs) < 3:
        errs.append("题目少于 3 道")
    for i, q in enumerate(qs):
        t = q.get("type")
        if t not in ("choice", "material", "debate"):
            errs.append("questions[%d].type 非法" % i)
        if not str(q.get("question", "")).strip():
            errs.append("questions[%d].question 为空" % i)
        if t == "choice":
            opts = q.get("options") or []
            if len(opts) != 4:
                errs.append("questions[%d] 选项不是 4 个" % i)
            if re.match(r"^\s*[A-D][.、．]", str(opts[0] if opts else "")):
                errs.append("questions[%d] 选项带了字母前缀" % i)
            if str(q.get("answer", "")).strip() not in ("A", "B", "C", "D"):
                errs.append("questions[%d].answer 非 A-D" % i)
        if t in ("material", "debate") and not (q.get("reference") or []):
            errs.append("questions[%d] 缺少参考答案" % i)
        if not str(q.get("explanation", "")).strip():
            errs.append("questions[%d].explanation 为空" % i)
    if len(b.get("quick_notes") or []) < 2:
        errs.append("quick_notes 不足 2 条")
    return errs


# ---------------------------------------------------------------- 落盘
def write_out(b):
    os.makedirs(ARCHIVE, exist_ok=True)
    latest_path = os.path.join(DATA, "latest.json")
    prev_id = 0
    if os.path.exists(latest_path):
        try:
            prev_id = int(json.load(open(latest_path, encoding="utf-8")).get("id") or 0)
        except Exception:
            prev_id = 0
    b["id"] = prev_id + 1
    payload = json.dumps(b, ensure_ascii=False, indent=2)
    with open(latest_path, "w", encoding="utf-8") as f:
        f.write(payload + "\n")
    with open(os.path.join(ARCHIVE, b["brief_date"] + ".json"), "w", encoding="utf-8") as f:
        f.write(payload + "\n")

    hist_path = os.path.join(DATA, "history.json")
    hist = {"data": []}
    if os.path.exists(hist_path):
        try:
            hist = json.load(open(hist_path, encoding="utf-8"))
        except Exception:
            hist = {"data": []}
    rows = [r for r in hist.get("data", []) if r.get("brief_date") != b["brief_date"]]
    rows.append({"brief_date": b["brief_date"], "title": b["title"]})
    rows.sort(key=lambda r: r.get("brief_date", ""), reverse=True)
    hist["data"] = rows[:120]
    with open(hist_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(hist, ensure_ascii=False, indent=2) + "\n")
    log("写入完成：data/latest.json + data/archive/%s.json（历史 %d 期）"
        % (b["brief_date"], len(hist["data"])))


def main():
    now = datetime.now(CST)
    date_str = os.getenv("BRIEF_TODAY") or now.strftime("%Y-%m-%d")
    log("== 生成 %s 晨报 ==" % date_str)

    latest_path = os.path.join(DATA, "latest.json")
    if os.path.exists(latest_path) and not os.getenv("FORCE_REBUILD"):
        try:
            cur = json.load(open(latest_path, encoding="utf-8")).get("brief_date")
        except Exception:
            cur = None
        if cur == date_str:
            log("今天已生成过（%s），跳过。" % cur)
            return
    if os.path.exists(os.path.join(ARCHIVE, date_str + ".json")) and not os.getenv("FORCE_REBUILD"):
        log("archive 已存在 %s，跳过。" % date_str)
        return

    pool_nat, pool_sz = collect()
    if len(pool_nat) < 3 or len(pool_sz) < 3:
        raise SystemExit("候选不足（国家 %d / 深圳 %d），本次不更新。" % (len(pool_nat), len(pool_sz)))

    brief = make_brief(pool_nat, pool_sz, date_str)
    errs = validate(brief)
    if errs:
        log("校验未通过：")
        for e in errs:
            log("  - " + e)
        raise SystemExit(1)
    write_out(brief)
    log("✅ 完成")


if __name__ == "__main__":
    main()