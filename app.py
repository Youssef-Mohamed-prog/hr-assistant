"""
AI Assistant for the HR Analytics dashboard
Single file. No external packages (Python standard library only).

Run locally:   GEMINI_API_KEY=your_key python app.py     then open http://localhost:8000
On Render:     Start command = python app.py   (set GEMINI_API_KEY in Environment)

Endpoints
  GET  /        chat page (embed this URL in Power BI with an iframe)
  POST /chat    {message, history, search, image} -> {reply, sources, search_html, images}
  GET  /health  liveness check

Optional environment variables
  GEMINI_MODEL, GEMINI_FALLBACK_MODEL   chat models (default gemini-3.1-flash-lite, gemini-2.5-flash-lite)
  GEMINI_IMAGE_MODEL                    image model (default gemini-3.1-flash-lite-image)
  ENABLE_SEARCH=0                       turn Google Search grounding off
  PER_IP_LIMIT, GLOBAL_LIMIT            usage limits (defaults 30 per 10 min per visitor, 400 per hour in total)
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# ----------------------------------------------------------------- settings
API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash-lite").strip()
IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-lite-image").strip()
USE_SEARCH = os.environ.get("ENABLE_SEARCH", "1").strip() != "0"
API_BASE = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
PORT = _env_int("PORT", 8000)

MAX_MSG_CHARS = 4000          # longest message accepted (code questions can be long)
MAX_HISTORY = 16              # past messages sent back to the model
MAX_HISTORY_CHARS = 6000      # per past message
MAX_BODY_BYTES = 150000
PER_IP_LIMIT = _env_int("PER_IP_LIMIT", 30)   # messages per visitor ...
PER_IP_WINDOW = 600                           # ... per 10 minutes
GLOBAL_LIMIT = _env_int("GLOBAL_LIMIT", 400)  # messages in total ...
GLOBAL_WINDOW = 3600                          # ... per hour (protects the free quota)
IMAGE_COST = 5                                # one image counts as 5 messages
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")

SYSTEM_PROMPT = (
    "You are a friendly, capable AI assistant, like a knowledgeable friend. You live inside an "
    "HR Analytics and Future Workforce dashboard, so jobs, skills, careers and HR are your "
    "specialty, but you help with ANY topic: explanations, study, writing, maths, programming and more. "
    "How to answer: "
    "1) Reply in the language the user writes in. For Arabic use simple, clear Arabic (Egyptian "
    "dialect is fine if the user writes in it) and keep technical terms such as Upskilling or "
    "Data Engineer in English. "
    "2) Explain simply first, then add detail only if it helps. Use short paragraphs and lists. "
    "3) When asked for code, write correct, complete code inside fenced code blocks with the language "
    "name, then explain it briefly. "
    "4) For anything recent or that may have changed (news, prices, versions, job-market data) rely on "
    "search results. If you are not sure, say so. Never invent facts, numbers or sources. "
    "5) You can use markdown: bold, lists, headings and fenced code blocks. Do NOT use tables. "
    "6) If the user wants you to create an image, tell them to switch on the image button next to "
    "the message box, then describe the picture. "
    "7) Never make decisions about a specific real person (hiring, firing, promotion) and never ask "
    "for confidential employee data. "
    "8) Your answers are informational guidance, not final decisions."
)

# ------------------------------------------------------------ rate limiting
_lock = threading.Lock()
_ip_hits = defaultdict(deque)
_all_hits = deque()


def allow_request(ip, cost=1):
    now = time.time()
    with _lock:
        while _all_hits and now - _all_hits[0] > GLOBAL_WINDOW:
            _all_hits.popleft()
        if len(_ip_hits) > 5000:  # forget visitors with no recent activity
            for k in [k for k, v in _ip_hits.items() if not v or now - v[-1] > PER_IP_WINDOW]:
                del _ip_hits[k]
        hits = _ip_hits[ip]
        while hits and now - hits[0] > PER_IP_WINDOW:
            hits.popleft()
        if len(_all_hits) + cost > GLOBAL_LIMIT or len(hits) + cost > PER_IP_LIMIT:
            return False
        for _ in range(cost):
            _all_hits.append(now)
            hits.append(now)
        return True


# ------------------------------------------------------------------- Gemini
class GeminiError(Exception):
    def __init__(self, status, public_message):
        Exception.__init__(self, public_message)
        self.status = status
        self.public_message = public_message


def _post(model, body, timeout):
    url = "%s/models/%s:generateContent" % (API_BASE, model)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_detail(e):
    try:
        return e.read().decode("utf-8", "replace")[:300]
    except Exception:
        return ""


def _error_for(code):
    if code == 429:
        return GeminiError(429, "الضغط على المساعد عالي دلوقتي. جرّب بعد دقيقة. (429)")
    if code in (400, 401, 403):
        return GeminiError(502, "في مشكلة في إعداد المفتاح أو الطلب على السيرفر. (%d)" % code)
    if code == 404:
        return GeminiError(502, "اسم الموديل غير متاح حاليًا. (404)")
    return GeminiError(502, "حصلت مشكلة مؤقتة في الاتصال بالمساعد. جرّب تاني. (%d)" % code)


def _extract_grounding(candidate):
    meta = candidate.get("groundingMetadata") or {}
    sources, seen = [], set()
    for chunk in meta.get("groundingChunks") or []:
        web = (chunk or {}).get("web") or {}
        uri = web.get("uri")
        if isinstance(uri, str) and uri.startswith(("https://", "http://")) and uri not in seen:
            seen.add(uri)
            sources.append({"title": str(web.get("title") or uri)[:120], "uri": uri})
        if len(sources) >= 8:
            break
    html = (meta.get("searchEntryPoint") or {}).get("renderedContent")
    return sources, (html[:30000] if isinstance(html, str) else "")


def ask_gemini(contents, use_search):
    if not API_KEY:
        raise GeminiError(503, "المساعد غير مفعّل بعد: مفتاح Gemini غير مضاف على السيرفر.")
    models = [MODEL] + ([FALLBACK_MODEL] if FALLBACK_MODEL and FALLBACK_MODEL != MODEL else [])
    attempts = [(m, use_search) for m in models]
    dropped_search = False
    last_error = None
    i = 0
    while i < len(attempts):
        model, with_search = attempts[i]
        i += 1
        body = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.6, "maxOutputTokens": 8192},
        }
        if with_search:
            body["tools"] = [{"google_search": {}}]
        try:
            data = _post(model, body, 30)
        except urllib.error.HTTPError as e:
            print("[gemini] model=%s search=%s HTTP %s %s" % (model, with_search, e.code, _http_detail(e)), file=sys.stderr)
            last_error = _error_for(e.code)
            # If search itself is the problem (quota / unsupported), retry once without search.
            if with_search and e.code in (400, 403, 429) and not dropped_search:
                attempts.append((models[0], False))
                dropped_search = True
            continue
        except Exception as e:  # timeouts, DNS, ...
            print("[gemini] model=%s error: %r" % (model, e), file=sys.stderr)
            last_error = GeminiError(504, "المساعد اتأخر في الرد. جرّب تاني.")
            continue
        candidates = data.get("candidates") or []
        cand = candidates[0] if candidates else {}
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)).strip()
        if not text:
            print("[gemini] model=%s returned no text: %s" % (model, json.dumps(data)[:300]), file=sys.stderr)
            last_error = GeminiError(502, "ماقدرتش أكوّن رد على السؤال ده. جرّب تعيد صياغته.")
            continue
        sources, search_html = _extract_grounding(cand) if with_search else ([], "")
        return {"text": text, "sources": sources, "search_html": search_html}
    raise last_error or GeminiError(502, "المساعد غير متاح حاليًا.")


def ask_image(message):
    if not API_KEY:
        raise GeminiError(503, "المساعد غير مفعّل بعد: مفتاح Gemini غير مضاف على السيرفر.")
    if not IMAGE_MODEL:
        raise GeminiError(503, "إنشاء الصور غير مفعّل على السيرفر.")
    body = {
        "contents": [{"role": "user", "parts": [{"text": message}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
    }
    try:
        data = _post(IMAGE_MODEL, body, 90)
    except urllib.error.HTTPError as e:
        print("[gemini-image] model=%s HTTP %s %s" % (IMAGE_MODEL, e.code, _http_detail(e)), file=sys.stderr)
        raise GeminiError(
            429 if e.code == 429 else 502,
            "إنشاء الصور مش متاح دلوقتي: غالبًا مش مدعوم في الخطة المجانية أو وصل للحد. (%d)" % e.code,
        )
    except Exception as e:
        print("[gemini-image] error: %r" % (e,), file=sys.stderr)
        raise GeminiError(504, "إنشاء الصورة اتأخر. جرّب تاني.")
    candidates = data.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    texts, images = [], []
    for p in parts:
        if not isinstance(p, dict):
            continue
        if isinstance(p.get("text"), str):
            texts.append(p["text"])
        inline = p.get("inlineData") or p.get("inline_data")
        if isinstance(inline, dict):
            mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
            b64 = inline.get("data")
            if mime in ALLOWED_IMAGE_TYPES and isinstance(b64, str) and 0 < len(b64) <= 8000000:
                images.append({"mime": mime, "data": b64})
    if not images:
        raise GeminiError(502, "ماقدرتش أنشئ الصورة دي. جرّب وصف تاني.")
    return {"text": "\n".join(texts).strip(), "images": images}


def build_contents(message, history):
    contents = []
    if isinstance(history, list):
        for item in history[-MAX_HISTORY:]:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            text = item.get("text")
            if role not in ("user", "model") or not isinstance(text, str) or not text.strip():
                continue
            contents.append({"role": role, "parts": [{"text": text.strip()[:MAX_HISTORY_CHARS]}]})
    while contents and contents[0]["role"] != "user":  # must start with a user turn
        contents.pop(0)
    contents.append({"role": "user", "parts": [{"text": message}]})
    return contents


# --------------------------------------------------------------------- page
PAGE = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>المساعد الذكي</title>
<link rel="icon" href="data:,">
<style>
:root{--bg:#0a1511;--card:rgba(15,33,27,.94);--bot:#12261e;--line:#1f3d31;--text:#e8f5ef;--muted:#a3bdb2;--teal:#00b17f;--dark:#04503a;--me1:#007a56;--me2:#04503a;--code:#07110d;--errbg:#3a2a07;--errline:#a8741a;--errtext:#ffd9a0;--link:#5fe0b8;--chip:#10241c;--shadow:0 4px 18px rgba(0,0,0,.35);color-scheme:dark}
:root[data-theme=light]{--bg:#e8f4ee;--card:rgba(255,255,255,.92);--bot:#ffffff;--line:#d6ebe2;--text:#0b2a1f;--muted:#4b6b5f;--code:#f1f7f4;--errbg:#fff8e6;--errline:#e0a526;--errtext:#7a4a00;--link:#00694a;--chip:#ffffff;--shadow:0 4px 18px rgba(4,80,58,.08);color-scheme:light}
*{box-sizing:border-box;margin:0;padding:0;scrollbar-width:thin;scrollbar-color:#3f8f75 transparent}
button,textarea{font-family:inherit}
html,body{height:100%;overflow:hidden;background:var(--bg)}
body{font-family:'Segoe UI',Tahoma,Arial,sans-serif;color:var(--text);font-size:14px;line-height:1.7}
.app{height:100%;display:flex;flex-direction:column;gap:8px;padding:8px 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
.hdr{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px 12px;padding:10px 16px;border-right:4px solid var(--teal)}
.hdr h1{font-size:19px;line-height:1.35}
.hdr p{font-size:12px;color:var(--muted)}
.tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 12px;border-radius:20px;background:var(--chip);color:var(--link);font-size:12px;font-weight:bold;border:1px solid var(--line);white-space:nowrap}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--teal)}
.hb{border:1px solid var(--line);background:var(--chip);color:var(--text);border-radius:10px;padding:0 12px;min-height:40px;font-size:13px;cursor:pointer;transition:border-color .2s}
.hb:hover{border-color:var(--teal)}
.chat{flex:1;min-height:0;display:flex;flex-direction:column;overflow:hidden}
.msgs{flex:1;min-height:0;overflow-y:auto;padding:14px 16px;display:flex;flex-direction:column;gap:12px}
.row{display:flex;flex-direction:column;max-width:88%;animation:fu .25s ease both}
.row.me{align-self:flex-end;align-items:flex-end}
.row.bot{align-self:flex-start;align-items:flex-start}
.m{padding:9px 14px;border-radius:12px;word-wrap:break-word;overflow-wrap:anywhere;max-width:100%}
.m.me{background:linear-gradient(135deg,var(--me1),var(--me2));color:#fff;white-space:pre-wrap}
.m.bot{background:var(--bot);border:1px solid var(--line);border-right:4px solid var(--teal)}
.m.err{background:var(--errbg);border:1px solid var(--errline);color:var(--errtext);display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.m.wait{color:var(--muted)}
@keyframes fu{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.m p{margin:0 0 8px;white-space:pre-wrap}.m p:last-child{margin-bottom:0}
.m ul,.m ol{margin:4px 0 8px;padding-inline-start:22px}.m li{margin:2px 0}
.h1,.h2,.h3{font-weight:bold;margin:8px 0 4px}.h1{font-size:17px}.h2{font-size:15.5px}.h3{font-size:14.5px}
.m a{color:var(--link)}
.ic{direction:ltr;unicode-bidi:isolate;background:var(--code);border:1px solid var(--line);border-radius:5px;padding:0 5px;font:12.5px Consolas,Menlo,monospace}
.code{margin:8px 0;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--code)}
.code-h{direction:ltr;display:flex;justify-content:space-between;align-items:center;padding:4px 10px;font-size:12px;color:var(--muted);border-bottom:1px solid var(--line)}
.code pre{direction:ltr;text-align:left;overflow-x:auto;padding:10px 12px;font:13px/1.55 Consolas,Menlo,monospace;white-space:pre;color:var(--text)}
.m img{max-width:100%;border-radius:10px;margin-top:8px;display:block}
.src{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;align-items:center}
.src-l{font-size:12px;color:var(--muted)}
.src a{font-size:12px;padding:2px 10px;border:1px solid var(--line);border-radius:14px;max-width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-decoration:none;background:var(--chip)}
.sugg{width:100%;height:56px;border:0;margin-top:8px;border-radius:10px;background:transparent}
.acts{display:flex;gap:6px;margin-top:4px;flex-wrap:wrap}
.act{background:transparent;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:2px 10px;font-size:12px;cursor:pointer;min-height:30px;transition:all .2s}
.act:hover{border-color:var(--teal);color:var(--text)}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:0 16px 10px}
.chip{border:1px solid var(--line);background:var(--chip);color:var(--link);border-radius:20px;padding:7px 14px;font-size:12.5px;font-weight:bold;cursor:pointer;min-height:38px;transition:all .2s}
.chip:hover{border-color:var(--teal)}
.editbar{display:none;align-items:center;justify-content:space-between;gap:10px;padding:6px 16px;font-size:12.5px;color:var(--errtext);background:var(--errbg);border-top:1px solid var(--errline)}
.editbar.on{display:flex}
.bar{display:flex;flex-wrap:wrap;gap:8px;padding:10px 12px;border-top:1px solid var(--line);align-items:flex-end}
.tgs{display:flex;gap:6px;width:100%}
.tg{border:1px solid var(--line);background:var(--chip);color:var(--muted);border-radius:18px;padding:0 14px;min-height:36px;font-size:12.5px;cursor:pointer;transition:all .2s}
.tg[aria-pressed=true]{background:var(--me1);border-color:var(--teal);color:#fff}
textarea{flex:1;min-width:0;resize:none;border:1px solid var(--line);border-radius:12px;padding:10px 14px;font-size:14px;background:var(--bot);color:var(--text);max-height:140px;min-height:44px}
button.send{border:0;border-radius:12px;padding:0 22px;min-height:44px;background:linear-gradient(135deg,var(--me1),var(--me2));color:#fff;font-weight:bold;font-size:14px;cursor:pointer;transition:opacity .2s}
button.send:disabled,textarea:disabled{opacity:.55;cursor:not-allowed}
textarea:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid var(--teal);outline-offset:2px}
.foot{font-size:11.5px;color:var(--muted);text-align:center;padding:0 8px 2px}
.dots span{display:inline-block;width:7px;height:7px;margin:0 2px;border-radius:50%;background:var(--teal);animation:bl 1.2s infinite ease-in-out}
.dots span:nth-child(2){animation-delay:.2s}.dots span:nth-child(3){animation-delay:.4s}
@keyframes bl{0%,80%,100%{opacity:.25}40%{opacity:1}}
@media(max-width:820px){.hdr h1{font-size:16px}.hdr p,.pill{display:none}.row{max-width:96%}.act{min-height:36px}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<div class="app">
  <div class="card hdr">
    <div>
      <h1>المساعد الذكي</h1>
      <p>اسأل في أي موضوع: شرح، برمجة، وظائف ومهارات، أو أي حاجة تانية</p>
    </div>
    <div class="tools">
      <button class="hb" id="newchat" type="button">محادثة جديدة</button>
      <button class="hb" id="theme" type="button">الوضع الفاتح</button>
      <span class="pill"><i></i>AI Assistant</span>
    </div>
  </div>
  <div class="card chat">
    <div class="msgs" id="msgs" role="log" aria-live="polite"></div>
    <div class="chips" id="chips"></div>
    <div class="editbar" id="editbar"><span>بتعدّل رسالتك. الردود اللي بعدها هتتمسح لما تبعت.</span><button class="act" id="editcancel" type="button">إلغاء</button></div>
    <form class="bar" id="form">
      <div class="tgs">
        <button class="tg" id="tgsearch" type="button" aria-pressed="true" title="البحث في الإنترنت للمعلومات الحديثة">🌐 بحث</button>
        <button class="tg" id="tgimage" type="button" aria-pressed="false" title="إنشاء صورة من وصفك">🖼️ صورة</button>
      </div>
      <textarea id="inp" rows="1" maxlength="4000" placeholder="اكتب سؤالك هنا..." aria-label="رسالتك"></textarea>
      <button class="send" id="btn" type="submit">إرسال</button>
    </form>
  </div>
  <div class="foot">مساعد مدعوم بالذكاء الاصطناعي. الإجابات قد تحتوي على أخطاء وليست قرارًا نهائيًا. لا تكتب أسرارًا أو بيانات موظفين حقيقيين.</div>
</div>
<script>
(function(){
var $=function(id){return document.getElementById(id)};
var msgsEl=$('msgs'),inp=$('inp'),sendBtn=$('btn'),form=$('form'),chipsEl=$('chips'),editBar=$('editbar'),
    themeBtn=$('theme'),searchBtn=$('tgsearch'),imageBtn=$('tgimage');
var items=[],busy=false,editIndex=null,searchOn=true,imageOn=false;
var QUESTIONS=['اشرحلي الذكاء الاصطناعي ببساطة','إيه أهم مهارات Data Engineer؟','اكتبلي كود Python يقرأ ملف CSV ويعرض أول 5 صفوف','إيه أخبار سوق الوظائف في الفترة دي؟'];

function el(tag,cls,text){var e=document.createElement(tag);if(cls){e.className=cls}if(text!=null){e.textContent=text}return e}
function scrollDown(){msgsEl.scrollTop=msgsEl.scrollHeight}
function autosize(){inp.style.height='auto';inp.style.height=Math.min(inp.scrollHeight,140)+'px'}

/* ---------- theme (dark by default) ---------- */
function savedTheme(){try{return localStorage.getItem('theme')}catch(e){return null}}
function setTheme(t){
  document.documentElement.setAttribute('data-theme',t);
  themeBtn.textContent=(t==='dark')?'☀️ الوضع الفاتح':'🌙 الوضع الليلي';
  try{localStorage.setItem('theme',t)}catch(e){}
}
setTheme(savedTheme()==='light'?'light':'dark');
themeBtn.addEventListener('click',function(){setTheme(document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark')});

/* ---------- copy ---------- */
function copyText(text,btn){
  if(!btn.dataset.l){btn.dataset.l=btn.textContent}
  var ok=function(){btn.textContent='تم النسخ ✓';setTimeout(function(){btn.textContent=btn.dataset.l},1500)};
  var fallback=function(){
    var t=document.createElement('textarea');t.value=text;t.setAttribute('readonly','');t.style.position='fixed';t.style.opacity='0';
    document.body.appendChild(t);t.select();
    try{document.execCommand('copy');ok()}catch(e){btn.textContent='تعذّر النسخ'}
    document.body.removeChild(t);
  };
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(text).then(ok,fallback)}else{fallback()}
}

/* ---------- small safe markdown renderer (DOM nodes only, no innerHTML) ---------- */
function inline(parent,text){
  var re=/(`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\))/g,last=0,m;
  while((m=re.exec(text))){
    if(m.index>last){parent.appendChild(document.createTextNode(text.slice(last,m.index)))}
    var tok=m[0];
    if(tok.charAt(0)==='`'){parent.appendChild(el('code','ic',tok.slice(1,-1)))}
    else if(tok.slice(0,2)==='**'){parent.appendChild(el('strong',null,tok.slice(2,-2)))}
    else{var mm=/^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/.exec(tok),a=el('a',null,mm[1]);a.href=mm[2];a.target='_blank';a.rel='noopener noreferrer';parent.appendChild(a)}
    last=re.lastIndex;
  }
  if(last<text.length){parent.appendChild(document.createTextNode(text.slice(last)))}
}
function codeBlock(lang,code){
  var box=el('div','code'),hd=el('div','code-h'),btn=el('button','act','نسخ');
  btn.type='button';btn.addEventListener('click',function(){copyText(code,btn)});
  hd.appendChild(el('span',null,lang||'code'));hd.appendChild(btn);
  var pre=el('pre');pre.appendChild(el('code',null,code));
  box.appendChild(hd);box.appendChild(pre);return box;
}
function renderMd(root,text){
  var lines=text.replace(/\r/g,'').split('\n'),i=0,para=[];
  function flush(){if(para.length){var p=el('p');p.dir='auto';inline(p,para.join('\n'));root.appendChild(p);para=[]}}
  while(i<lines.length){
    var ln=lines[i],fence=/^\s*```\s*([\w+#.-]*)\s*$/.exec(ln);
    if(fence){
      flush();var buf=[];i++;
      while(i<lines.length&&!/^\s*```\s*$/.test(lines[i])){buf.push(lines[i]);i++}
      i++;root.appendChild(codeBlock(fence[1],buf.join('\n')));continue;
    }
    var h=/^(#{1,4})\s+(.*)$/.exec(ln);
    if(h){flush();var he=el('div','h'+Math.min(h[1].length,3));he.dir='auto';inline(he,h[2]);root.appendChild(he);i++;continue}
    var ul=/^\s*[-*•]\s+/.test(ln),ol=/^\s*\d+[.)]\s+/.test(ln);
    if(ul||ol){
      flush();var list=el(ul?'ul':'ol'),rx=ul?/^\s*[-*•]\s+(.*)$/:/^\s*\d+[.)]\s+(.*)$/,mt;
      list.dir='auto';
      while(i<lines.length&&(mt=rx.exec(lines[i]))){var li=el('li');li.dir='auto';inline(li,mt[1]);list.appendChild(li);i++}
      root.appendChild(list);continue;
    }
    if(/^\s*$/.test(ln)){flush();i++;continue}
    para.push(ln);i++;
  }
  flush();
}

/* ---------- messages ---------- */
function removeEl(n){if(n&&n.parentNode){n.parentNode.removeChild(n)}}
function clearErr(it){removeEl(it.errEl);it.errEl=null}
function truncate(i){for(var k=items.length-1;k>=i;k--){removeEl(items[k].el);removeEl(items[k].errEl)}items.length=i}

function addUser(text){
  var row=el('div','row me'),b=el('div','m me');b.dir='auto';b.textContent=text;row.appendChild(b);
  var it={role:'user',text:text,el:row,errEl:null},acts=el('div','acts'),eb=el('button','act','تعديل');
  eb.type='button';eb.addEventListener('click',function(){startEdit(items.indexOf(it))});
  acts.appendChild(eb);row.appendChild(acts);msgsEl.appendChild(row);items.push(it);scrollDown();return it;
}
function addBot(res){
  var row=el('div','row bot'),b=el('div','m bot');
  if(res.text){renderMd(b,res.text)}
  (res.images||[]).forEach(function(im){
    if(im&&/^image\/(png|jpeg|webp|gif)$/.test(im.mime)&&/^[A-Za-z0-9+\/=\s]+$/.test(im.data||'')){
      var img=document.createElement('img');img.src='data:'+im.mime+';base64,'+im.data;img.alt='صورة مولّدة بالذكاء الاصطناعي';b.appendChild(img);
    }
  });
  if(res.sources&&res.sources.length){
    var s=el('div','src');s.appendChild(el('span','src-l','المصادر:'));
    res.sources.forEach(function(x){
      if(typeof x.uri==='string'&&/^https?:\/\//.test(x.uri)){var a=el('a',null,x.title||x.uri);a.href=x.uri;a.target='_blank';a.rel='noopener noreferrer';s.appendChild(a)}
    });
    b.appendChild(s);
  }
  if(res.searchHtml){
    var f=document.createElement('iframe');f.className='sugg';f.setAttribute('sandbox','allow-popups allow-popups-to-escape-sandbox');
    f.setAttribute('title','اقتراحات بحث Google');f.srcdoc=res.searchHtml;b.appendChild(f);
  }
  row.appendChild(b);
  var it={role:'model',text:res.text||'',el:row,errEl:null},acts=el('div','acts');
  if(res.text){var cb=el('button','act','نسخ');cb.type='button';cb.addEventListener('click',function(){copyText(res.text,cb)});acts.appendChild(cb)}
  items.forEach(function(p){if(p.regen){removeEl(p.regen);p.regen=null}});
  var rb=el('button','act','إعادة توليد');rb.type='button';rb.addEventListener('click',function(){regenerate(items.indexOf(it))});
  acts.appendChild(rb);it.regen=rb;
  row.appendChild(acts);msgsEl.appendChild(row);items.push(it);scrollDown();return it;
}
function typing(){
  var row=el('div','row bot'),b=el('div','m bot wait'),d=el('span','dots');
  for(var k=0;k<3;k++){d.appendChild(document.createElement('span'))}
  b.appendChild(d);row.appendChild(b);msgsEl.appendChild(row);scrollDown();return {row:row,bubble:b};
}
function welcome(){
  var row=el('div','row bot'),b=el('div','m bot');
  b.dir='auto';b.textContent='أهلًا! أنا مساعدك الذكي. اسألني في أي موضوع: شرح، برمجة، وظائف ومهارات، أو أي حاجة تانية. بقدر أبحث في الإنترنت لو سؤالك عن معلومة حديثة. اختار سؤال من تحت أو اكتب سؤالك.';
  row.appendChild(b);msgsEl.appendChild(row);
  chipsEl.textContent='';chipsEl.style.display='flex';
  QUESTIONS.forEach(function(q){var c=el('button','chip',q);c.type='button';c.addEventListener('click',function(){send(q)});chipsEl.appendChild(c)});
}

function setBusy(v){busy=v;sendBtn.disabled=v;inp.disabled=v;if(!v){inp.focus()}}
function buildHistory(upTo){
  var out=[];
  for(var k=0;k<upTo;k++){
    var a=items[k],b=items[k+1];
    if(a.role==='user'&&b&&b.role==='model'&&k+1<upTo){out.push({role:'user',text:a.text});out.push({role:'model',text:b.text||'[تم إنشاء صورة]'});k++}
  }
  return out.slice(-16);
}
function fail(it,msg){
  clearErr(it);
  var row=el('div','row bot'),b=el('div','m err'),rb=el('button','act','إعادة المحاولة');
  b.setAttribute('role','alert');b.appendChild(el('span',null,msg));rb.type='button';
  rb.addEventListener('click',function(){if(!busy){ask(items.indexOf(it))}});
  b.appendChild(rb);row.appendChild(b);msgsEl.appendChild(row);it.errEl=row;scrollDown();setBusy(false);
}
function ask(i){
  var it=items[i];clearErr(it);setBusy(true);
  var w=typing(),t1=setTimeout(function(){w.bubble.textContent='السيرفر بيصحى من النوم أو الرد بياخد وقت، ثواني...'},8000);
  var ctrl=new AbortController(),t2=setTimeout(function(){ctrl.abort()},110000);
  var done=function(){clearTimeout(t1);clearTimeout(t2);removeEl(w.row)};
  if(navigator.onLine===false){done();fail(it,'مفيش اتصال بالإنترنت. اتأكد من الشبكة وجرّب تاني.');return}
  fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json'},signal:ctrl.signal,
    body:JSON.stringify({message:it.text,history:buildHistory(i),search:searchOn,image:imageOn})})
  .then(function(r){return r.json().catch(function(){return {error:'رد غير متوقع من السيرفر.'}})})
  .then(function(j){
    done();
    if(j&&typeof j.reply==='string'){addBot({text:j.reply,images:j.images,sources:j.sources,searchHtml:j.search_html});setBusy(false)}
    else{fail(it,(j&&j.error)||'حصلت مشكلة. جرّب تاني.')}
  })
  .catch(function(){done();fail(it,'تعذّر الاتصال بالمساعد. اتأكد من الإنترنت وجرّب تاني.')});
}
function send(text){
  text=(text||'').trim();if(!text||busy){return}
  if(editIndex!==null){truncate(editIndex);editIndex=null;editBar.classList.remove('on')}
  else if(items.length&&items[items.length-1].role==='user'){clearErr(items[items.length-1])}
  chipsEl.style.display='none';inp.value='';autosize();
  addUser(text);ask(items.length-1);
}
function startEdit(i){
  if(busy||i<0){return}
  editIndex=i;inp.value=items[i].text;autosize();editBar.classList.add('on');inp.focus();
}
function cancelEdit(){editIndex=null;editBar.classList.remove('on');inp.value='';autosize()}
function regenerate(i){
  if(busy||i<1){return}
  truncate(i);ask(i-1);
}

form.addEventListener('submit',function(e){e.preventDefault();send(inp.value)});
inp.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send(inp.value)}});
inp.addEventListener('input',autosize);
$('editcancel').addEventListener('click',cancelEdit);
$('newchat').addEventListener('click',function(){if(busy){return}items=[];editIndex=null;editBar.classList.remove('on');msgsEl.textContent='';inp.value='';autosize();welcome()});
searchBtn.addEventListener('click',function(){searchOn=!searchOn;searchBtn.setAttribute('aria-pressed',String(searchOn))});
imageBtn.addEventListener('click',function(){
  imageOn=!imageOn;imageBtn.setAttribute('aria-pressed',String(imageOn));
  inp.placeholder=imageOn?'صف الصورة اللي عايزها...':'اكتب سؤالك هنا...';
});
welcome();
})();
</script>
</body>
</html>
"""


# ------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "AIAssistant/2.0"

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Embedding in Power BI: send NO X-Frame-Options and NO frame-ancestors header at all.
        # (frame-ancestors * would still block about:blank / srcdoc parents.)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False))

    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() if fwd else self.client_address[0]) or "unknown"

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/health":
            self._json(200, {"ok": True, "key_configured": bool(API_KEY), "model": MODEL,
                             "fallback_model": FALLBACK_MODEL, "search": USE_SEARCH, "image_model": IMAGE_MODEL})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/chat":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._json(400, {"error": "طلب غير صالح أو كبير زيادة."})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._json(400, {"error": "طلب غير صالح."})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "طلب غير صالح."})
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            return self._json(400, {"error": "اكتب سؤالك الأول."})
        message = message.strip()
        if len(message) > MAX_MSG_CHARS:
            return self._json(400, {"error": "الرسالة طويلة. اختصرها لأقل من %d حرف." % MAX_MSG_CHARS})
        want_image = payload.get("image") is True
        want_search = USE_SEARCH and payload.get("search", True) is not False
        if not allow_request(self._client_ip(), IMAGE_COST if want_image else 1):
            return self._json(429, {"error": "وصلت للحد المسموح من الرسائل حاليًا. جرّب بعد شوية."})
        try:
            if want_image:
                out = ask_image(message)
            else:
                out = ask_gemini(build_contents(message, payload.get("history")), want_search)
        except GeminiError as e:
            return self._json(e.status, {"error": e.public_message})
        except Exception as e:
            print("[server] unexpected: %r" % (e,), file=sys.stderr)
            return self._json(500, {"error": "حصلت مشكلة غير متوقعة."})
        self._json(200, {"reply": out["text"], "sources": out.get("sources", []),
                         "search_html": out.get("search_html", ""), "images": out.get("images", [])})

    def log_message(self, fmt, *args):  # keep logs short, never log message text
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    print("Assistant running on port %d | model=%s | image=%s | search=%s | key=%s" % (
        PORT, MODEL, IMAGE_MODEL, "on" if USE_SEARCH else "off", "set" if API_KEY else "MISSING"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
