"""
AI Assistant for the HR Analytics dashboard
Single file. No external packages (Python standard library only).

Run locally:   GEMINI_API_KEY=your_key python app.py     then open http://localhost:8000
On Render:     Start command = python app.py   (set GEMINI_API_KEY in Environment)

Endpoints
  GET  /        chat page (embed this URL in Power BI with an iframe)
  POST /chat    {message, history, search, image} -> {reply, sources, search_html, images}
  GET  /health  liveness check
  GET  /manifest.webmanifest, /sw.js, /icon-*.png   make the page installable as an app (PWA)

Optional environment variables
  GEMINI_MODEL, GEMINI_FALLBACK_MODEL   chat models (default gemini-3.1-flash-lite, gemini-2.5-flash-lite)
  GEMINI_IMAGE_MODEL                    image model (default gemini-3.1-flash-lite-image)
  BUILT_BY, PROJECT_NAME                who/what the assistant says it belongs to (e.g. BUILT_BY=Youssef Mohamed)
  ENABLE_SEARCH=0                       turn Google Search grounding off
  PER_IP_LIMIT, GLOBAL_LIMIT            usage limits (defaults 30 per 10 min per visitor, 400 per hour in total)
"""
import base64
import hashlib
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
PROJECT_NAME = os.environ.get("PROJECT_NAME", "HR Analytics and Future Workforce Intelligence").strip()
BUILT_BY = os.environ.get("BUILT_BY", "").strip()   # e.g. "Youssef Mohamed" - set it on Render

MAX_MSG_CHARS = 4000         # longest message accepted (code questions can be long)
MAX_HISTORY = 16              # past messages sent back to the model
MAX_HISTORY_CHARS = 6000      # per past message
MAX_BODY_BYTES = 150000
PER_IP_LIMIT = _env_int("PER_IP_LIMIT", 30)   # messages per visitor ...
PER_IP_WINDOW = 600                           # ... per 10 minutes
GLOBAL_LIMIT = _env_int("GLOBAL_LIMIT", 400)  # messages in total ...
GLOBAL_WINDOW = 3600                          # ... per hour (protects the free quota)
IMAGE_COST = 5                                # one image counts as 5 messages
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")

_BASE_PROMPT = (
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


def _identity_prompt():
    who = (" built by %s" % BUILT_BY) if BUILT_BY else ""
    return (
        "About yourself: you are the AI Assistant (in Arabic: المساعد الذكي) of the project \"%s\"%s. "
        "You run on top of Google's Gemini model. If someone asks who made you, who built you or what "
        "model you are, answer truthfully and simply: you are this project's assistant%s, powered by "
        "Google's Gemini. Never claim that you personally trained the underlying model, and never hide "
        "that Gemini powers you. " % (PROJECT_NAME, who, who)
    )


SYSTEM_PROMPT = _identity_prompt() + _BASE_PROMPT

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
<meta name="description" content="مساعد ذكي للموارد البشرية وسوق الوظائف والمهارات">
<meta name="theme-color" content="#0a1511" id="themecolor">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/png" href="/icon-192.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="المساعد الذكي">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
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
[hidden]{display:none!important}
.hb.inst{border-color:var(--teal);color:var(--link);font-weight:bold}
.modal{position:fixed;inset:0;z-index:50;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(0,0,0,.6)}
.box{width:100%;max-width:440px;padding:18px 20px;background:var(--bot)}
.box h2{font-size:17px;margin-bottom:6px}
.box p{font-size:13px;color:var(--muted);margin-bottom:8px}
.box ol{padding-inline-start:22px;margin:6px 0 16px}.box li{margin:6px 0}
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
      <button class="hb inst" id="install" type="button" hidden>📲 تثبيت التطبيق</button>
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
<div class="modal" id="instmodal" hidden>
  <div class="card box" role="dialog" aria-modal="true" aria-labelledby="insttitle">
    <h2 id="insttitle">تثبيت المساعد كتطبيق</h2>
    <p id="instwhere"></p>
    <ol id="instbody"></ol>
    <button class="hb" id="instclose" type="button">تمام</button>
  </div>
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
  var tc=$('themecolor');if(tc){tc.setAttribute('content',t==='dark'?'#0a1511':'#e8f4ee')}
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

/* ---------- install as an app (PWA) ---------- */
var installBtn=$('install'),instModal=$('instmodal'),instBody=$('instbody'),instWhere=$('instwhere'),instClose=$('instclose');
var deferredPrompt=null,lastFocus=null;
var inFrame=false;try{inFrame=window.self!==window.top}catch(e){inFrame=true}
var standalone=(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches)||window.navigator.standalone===true;
var ua=navigator.userAgent||'';
var isIOS=/iPad|iPhone|iPod/.test(ua)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
var isAndroid=/Android/i.test(ua);
var isSafari=/safari/i.test(ua)&&!/chrome|chromium|crios|fxios|edg|android/i.test(ua);
function showInstall(){if(!inFrame&&!standalone){installBtn.hidden=false}}
function installSteps(){
  if(isIOS){return {where:'على الآيفون أو الآيباد:',steps:['اضغط زر المشاركة ⬆️ (في Safari تحت، وفي Chrome فوق جنب شريط العنوان).','اختار «إضافة إلى الشاشة الرئيسية» (Add to Home Screen).','اضغط «إضافة»، وهتلاقي أيقونة المساعد على الشاشة الرئيسية.','لو مش لاقي الخيار ده، افتح الرابط في Safari وجرّب تاني.']}
  }
  if(isAndroid){return {where:'على أندرويد (Chrome):',steps:['اضغط على النقط التلاتة ⋮ فوق.','اختار «تثبيت التطبيق» أو «إضافة إلى الشاشة الرئيسية».','أكّد، وهتلاقي الأيقونة على الشاشة الرئيسية.']}
  }
  if(isSafari){return {where:'على ماك (Safari):',steps:['من قايمة File اختار «Add to Dock».','اضغط «Add»، وهيظهر المساعد كتطبيق في الـ Dock.']}
  }
  return {where:'على الكمبيوتر (Chrome أو Edge):',steps:['دوس على أيقونة التثبيت 🖥️ في آخر شريط العنوان.','أو من قايمة ⋮ اختار «تثبيت المساعد الذكي».','أكّد، وهيفتح كتطبيق مستقل وتلاقيه في قايمة Start.']}
}
function openInstall(){
  var s=installSteps();instWhere.textContent=s.where;instBody.textContent='';
  s.steps.forEach(function(t){instBody.appendChild(el('li',null,t))});
  lastFocus=document.activeElement;instModal.hidden=false;instClose.focus();
}
function closeInstall(){if(!instModal.hidden){instModal.hidden=true;if(lastFocus&&lastFocus.focus){lastFocus.focus()}}}
window.addEventListener('beforeinstallprompt',function(e){e.preventDefault();deferredPrompt=e;showInstall()});
window.addEventListener('appinstalled',function(){deferredPrompt=null;installBtn.hidden=true;closeInstall()});
if(isIOS||isSafari){showInstall()}
installBtn.addEventListener('click',function(){
  if(deferredPrompt){
    var p=deferredPrompt;deferredPrompt=null;
    try{p.prompt()}catch(e){openInstall();return}
    if(p.userChoice&&p.userChoice.then){p.userChoice.then(function(c){if(c&&c.outcome==='accepted'){installBtn.hidden=true}})}
  }else{openInstall()}
});
instClose.addEventListener('click',closeInstall);
instModal.addEventListener('click',function(e){if(e.target===instModal){closeInstall()}});
document.addEventListener('keydown',function(e){if(e.key==='Escape'){closeInstall()}});
if('serviceWorker' in navigator&&(location.protocol==='https:'||location.hostname==='localhost'||location.hostname==='127.0.0.1')){
  window.addEventListener('load',function(){try{navigator.serviceWorker.register('/sw.js').catch(function(){})}catch(e){}});
}
welcome();
})();
</script>
</body>
</html>
"""


# ------------------------------------------------- installable app (PWA) files
# Original icon (chat bubble + sparkle), embedded so the whole app stays a single file.
_ICON_512 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAMAAADDpiTIAAADAFBMVEX////T6eNNqI4Cl20ClmwClWsClGoCk2oCkmkCkWkC"
    "kWgCkGgCkGcCj2cCjmcCjmYCjWYCjWUCjGUCjGQCi2QCimQCimMCiWMCiWICiGICh2ICh2EChmEChmAChWAChV8Bq3sBqHkB"
    "p3gBpncBpXcBpHYBpHUBo3UBonUBonQBoXQBoXMBoHMBn3MBn3IBnnIBnnEBnXEBnXABnHABm3ABm28Bmm8Bmm4BmW4BmW0B"
    "mG4BmG0Bl20Bl2wBlmwBlmsBlWwBlWsBlGsBlGoBk2oBk2kBkmkBkmgBkWkBkWgBkGgBkGcBj2cBj2YBjmYBjWYBjWUBjGUB"
    "jGQBi2QBimQBimMBiWMBiWIBiGIBiGEBh2EBhmABhWAAr30ArXwArHsAq3sAqnoAqXkAqHkAp3gApncApXYApHYAo3UAonQA"
    "oXQAoHMAn3IAnnEAnXEAnHAAmm4OfF0Df1sDfVoDfFkDe1kDe1gDelgDeVgDeVcDeFcDeFYDd1YDd1UDdlYDdlUDdVUDdVQD"
    "dFQDdFMDc1MDclMDclIChF8Cg18Cg14Cgl4Cgl0CgV0CgVwCgF0CgFwCf1wCf1sCflsCfloCfVoCfFoCfFkCe1kCe1gCelgC"
    "elcCeVgCeVcCeFcCeFYCd1YCd1UCdlUCdVUCdVQCdFQCdFMCc1MCc1ICclIBhF8Bg14Bgl0FcFEDcVIDcVEDcFEDcFAFb1ED"
    "b1EDb1ACcVICcVECcFECcFACb1AEblADblADbk8DbU8DbU4CblACbk8CbU8EbE4DbE4Da04Da00CbE4Ca00Dak0DakwCakwD"
    "aUwDaUsEaEsDaEwDaEsCaUwEZ0oDZ0sDZ0oEZkoDZkoDZkkEZUkDZUkDZUgEZEgDZEkDZEgEY0gDY0gDY0cEYkcDYkcDYkYE"
    "YUYDYUYEYEUDYEYDYEUEX0UDX0UDX0QEXkQDXkQEXUMDXUQDXUMEXEMDXEIEW0IDW0IEWkEDWkEEWUADWUAEWEADWEAEVz8D"
    "Vz8EVj4EVT4EVD0EUzwEUjvcc+pPAAAvhElEQVR42u2de3xV5ZX3n70DCmK4GS4ZQmg7vXhB1NfrCOLLxQwJIYAUoei8bae1"
    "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"
    "f03/TPlf6R8dgCv/7wcHgP5z5X89AYIv/z/Dl/8d/YMDdPM/T/7H7uMRXPmftv99TUz5X+kfB4Ap/+/b37SvqYkv/yv9owOw"
    "5X95B5Ar/0sH+MxxAIb838Sa//8ecgCe/K8/AeDK/zIDtAMw5P8m1vyvzmd//0zw5v9n2fK/6j85QDf/M+R/xwGY8r/zBABL"
    "/nf0jw7Amf8PNLHlfzkBn30m+PK/vAPIk/+1/mEAGPP/Ac78L/UPA8CV/9UnAGz5X/UfIoAr/4P+D3Dlf0f/OABM+V/q/1m2"
    "/C8n4HPtAOz4/wB3/lfnc8GV/+mi/rPkf1L/5+QATPn/AHP+/0zNgODK/5D/Bzjzv8sBGPP/Ab78Lyfgc7UD8ON/yn8kAJ78"
    "/7lTgjH/4wbAlv8/Q/mjAzDlf8r/Q4z5/3OZAJ8Ltvx/gDf/KwOAHYAp/2v658r/egIEU/53fwLIj/+1/GkHYMr/Uv98+d8Z"
    "ALb8f5A3/38e2gF48j/RP6qfJ/+7IoAn/x/U6c+V/50BYMr/rvznyf8uB+DM/8+z5f/QDsCU/1+S+mfL/6EIYMr/Tvoz5X/X"
    "AHTzP0f+D3cAlvz/PGv+dwaAKf/jJwCHXnr+Bbb8H3IApvyv058r/zsDwJf/XwjTPzf+DzlAiTv/Qw6g1A/yLyt3EYA7/V38"
    "D9v/g+gAC8LVH+4AdRvUBlAHDLhR5n99PTrA5mXLlkP3I9TvdoCQ+hsbdzRK9ePp2Pu/Q/mPGQDyf0WnP+X/a6H8D20ASv0h"
    "B2i2/UMGvIvqdzuAS/2n9PaPLiC7H9r+mzlAhPrdDoAGEPHr3y4HcKm/he67HECrH/Rfthq3f9J/aAOYt1amf9j+72wACx7U"
    "6r8b9b/evQGA/mtD+tfpH7YBtKD/fKV/qX7S/y/C9P/Lznn/9385+ocEwPSX+nfuALx+1Nn+3fu/4wBh+j/ZXP8u+o+q/5D6"
    "f9/G/n/Wrf9Por7/w/37X5/FsAGQA0TRfwv7f7nM/8qW7v89FNr+af+/19H/ItL/Yr3/b1T3/+QGsFnu/3mh/T9/xRba/0H/"
    "j0v9Nyj90/7fuMM5ezvt/d+HVf5H1/+vjrrT/023/uG8c/zEO87+j/p/V+n/PdI/zsApff/vtLP/n3bn/0eh+39n1P2/s2ec"
    "7f+s3v5h//84yvs/o+i/zf1fnv8BDDH5DAJuVWUAAAAASUVORK5CYII="
)
_ICON_192 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAMAAABlApw1AAADAFBMVEX////3+/rZ7efB39ak0MSDxrNtu6VLoooYkm8Cl20C"
    "lmwClWsClGsCk2oCk2kCkmkCkWkCkWgCkGgCkGcCj2cCjmcCjmYCjWYCjWUCjGUCi2QCimQCimMCiWMCiWICiGICh2ICh2EC"
    "hmEChmABrHwBqnoBqXkBqHkBp3gBpncBpXcBpXYBpHYBpHUBo3UBonUBonQBoXQBoXMBoHMBn3MBn3IBnnIBnnEBnXEBnXAB"
    "nHABm3ABm28Bmm8Bmm4BmW4BmG4BmG0Bl20Bl2wBlmwBlmsBlWsBlGsBlGoBk2oBk2kBkmkBkWgBkGgBkGcBj2cBj2YBjmYB"
    "jWYBjWUBjGUBjGQBi2QBimMBiWMBiWIBiGIBiGEBh2EBhmEBhmAAr30ArXwArHsAq3sAqnoAqXkAqHgAp3gApncApXYApHYA"
    "o3UAonQAoXQAoXMAoHMAn3IAnnEAnXEAnHAAm28Amm8RgGADf1wDflsDfVoDfFkDe1kChWAChV8ChF8Cg18Cg14Cgl4Cgl0C"
    "gV0CgVwCgF0CgFwCf1wCf1sCflsCfloCfVoCfFoCfFkCe1kCe1gLd1gDelgDeVgDeVcDeFcDeFYDd1YDd1UDdlUDdVUDdVQD"
    "dFQDdFMDc1MDclICelgCelcCeVcCeFcCeFYCd1YCd1UCdlUCdVUCdVQCdFQCdFMCc1MCclIBhV8BhF8Bg14Bgl0DcVIDcVEC"
    "cVICcVEDcFEDcFACcFECcFADb1ACb1ADblADbk8Cbk8DbU8DbU4CbU8CbU4DbE4CbE4Da04Da00Ca00Dak0DakwCakwDaUwD"
    "aUsEaEsDaEsEZ0oDZ0sDZ0oEZkoDZkoDZkkEZUkDZUkDZUgEZEgDZEkDZEgEY0gDY0gDY0cEYkcDYkcDYkYEYUYDYUYEYEUD"
    "YEYDYEUEX0UDX0UDX0QEXkQDXkQEXUQEXUMDXUMEXEMEXEIDXEMDXEIEW0IDW0IEWkEDWkEEWUADWUAEWEADWEAEVz8DVz8E"
    "Vj4DVj4EVT4EVD0EUzwEUjsPMIkOAAANGUlEQVR42tWceViUxx3Hf7v77vuuiSmK1gO1qHjHGo94BCUGtZ6gpVStrcb7TszR"
    "LolYotIuIIJaK7VS2CCUakFTNdSihBosQkmpVEutilYRidZbQxSRozPvLLCsu/DO7PvSZ4a/eZ6Zz+/7ft7ZmXkHFtq1RQsX"
    "9Vm8aHGfJX2WLFm6ZGnfZX2X9Vveb3n/Ff1XDFg5YOXAVQNXDVr98urBawavGbJ2yNpX3hr69rB1w9eNeGfEO6++O/LdUe+N"
    "HjPm/TG+vj/2HTf2J+Ne9xv/+vjx/uP9/Sf6T2wzadJ3Xpg8afKLU6dMbTvtpekvzfCY4RHQLqD9TM+ZnrM6frdjUKegTsGd"
    "gzvP7jq76xyvOV5zu83tPq/HvB4/9P6R9/xe83u92fvN3gc2/HTDwbCPwj75aOPGP2wK3xQebgmHhU1GsGjRYtSWoLYUtWXL"
    "+i1bvrz/8hUrBqxYuXLgykGrBr08ePXg1UPWDBnyytqhQ4e9PWz4iHUjRoxEbdToUWNQe83X13fs2HHjxvmh/qP2hr+//4QJ"
    "EydMQm0yalOmTJ06bdr0aTNQCwgIaB8YOLPDrFmzOgYFBXX6XufgLl1t/e/WfW73Hj3mfcsb9b8Xar19fHw2oP6HobYRtU2b"
    "Nm8OD/9ZuAUc+Peh5D9M5j+S8H8N8X9f5u/nyH+ijf+LiH9bxP8bNv7tbfw7Ev7fb+D/Axv/+Yj/AsT/gM+BDWGI/yeI/6aN"
    "m238LT+HpvztC4D5L7PxH0D4r0L819j4Dxv2FuJvwz9q9GjM39fG3w81mf8bMv+JLfLvRPjX9797A39vwr+3M/5oBJbGCmiU"
    "/zZa5t9iiQgB5/nv6yz/mP+3XeR/tF3+/VrOv4ez/GP+Xk34t5B/1CLAjfwPt8//ew38HfI/wWn+Pezy/81m8t+zPv8HEf+N"
    "TfNvibBE1g/AMf+oAA35H9jIf7Vd/kfg/L/qLP+Ev79/s/kPUCH/loiISODV/4R/lO0Z4ND/mH9kZGQU8Op/wn8LHgCf/rdE"
    "Yv5RW4BX/xP+0R8Ar/6X+UdHRQOv/o+KxPyj0QA49T/O/5ZoNABe/U/4b/0QePU/zj9qMcCr/zH/mA9j1gOv/t8i84+JAV79"
    "j/MfszV2PfDqf5l/bEws8Op/nP/Y9dtCgVf/4/zHxMZuA179j/O/LdQaCrz6H+c/1rrNCrz6n/C37gBe/Y/zv81qtQKv/if8"
    "k3YAr/7H+bcm7UgCXv1P+CftBF79j/NvTUpKAl79T/jv3Qm8+t+ahPjv3bkXePU/4Z/8S+DV/4T/3mTg1f+Ef8ou4NX/mH9y"
    "yq4U4NX/hP9v44BX/yclJyfvSklJBV79T/inxgGv/sf5T0mNQxXg1P+Ef+pu4NX/mP+vUnenAq/+J/z37QZe/Y/zn/q73fuA"
    "V/8T/vt+Dbz6H+Uf8d+zH3j1P+G/fw+o4X+TJIlGyiZKkskd/6fK/PfEg7v+N4mCHhibXhBNrP4n/H8fD+75XzKAm81gYvO/"
    "zH9/fBq443+TACo0wcTif8I/LR7c8L+kA1WaTmLwP+H/mwRg978IqjWR3v+Ef1oCKPC/n1P/G0HFZqT2v8w/LSEdWP2vav9R"
    "DWj9T/inJwCj/yVQuUmU/if8ExKBzf8mndoD0Jno/E/4pycCm//1oHoz0Pk/QeafeASY5v8iaNAk6vynJx5JBJb5/wt6LQag"
    "D6HxP+GfeAhY5v+aFACVgDb/RxI/PQQs83+DNgMw0Pgf8z90+PBRYJj/t9FpMwBdCGX+Pz109DAwzP8lAK0ypNz/qP+I/+EM"
    "YFj/MWo1ACNl/o8e/lMGMKz/KJ9EUz4sAoX/D8n8MzKBYf1HebdEuqfFsJWW/7EMYFj/Uf4WoPzBpqfwv8z/2B9RBejXf5T3"
    "qI3ztOlcFYaa/7FMYFj/UU50mnNhGVwVhsL/GSj/qB0HhvUf5VbxaOuUtdGVx6j5f5YJDOv/igdgCuzgNEMmk4t/oPA/zn/m"
    "8cwsYFj/V5ygQM8gZ9MmIdhLcFUBSv6fHQeG9X/FDuoQ1KXz88oytOvWy+zcZPX+T27Z/zj/x7OysoFh/V+p1T2DOs/xeu4x"
    "NrbzWhBmMTutAS3/rBNZwLD+r7QAQV3mePXwtjeOTi9Iwd16hVmirSmSkyVJCv/j/Gdl4wrQr/8rVBDmP897gf3PZzwAr/lh"
    "lg8+jkszCXrd8xWgyv+JrM+zgWH9X1mAgrrMRvx7+YQ5hEjoiflvdxohCv/j/KOWAwzr/4r635bw733wo3AHExlCPo7b7vwh"
    "psz/59k52cCw/6skP+2C5xD+GzeHRzgsohpT0lxolML/hP+fUQXo939bfgFItvz7IP7hkVFbHZaxza5eZJT5z8k+mQMM+78t"
    "/TI0tm3IP+IfGRUdY02S7DMjuppK7FXuf8wftVxg2P9tPvxGk2dQY/4x//XWnclx+yShIUgGVxNyyvyfzMnNAYb932a2jIym"
    "GYEdiP9t+Zf5o/7HpyVul4wGXbPTaQr/4/zn5P4lFxj2f11GR5SmewR6OuR/vfUXKaj/6YlHM0+YJbHZnzgU+T8p8z+FBuBq"
    "/d/1/m9z+Rekdnb5t+efYRJb/ClH4f8cmX9uHjDs/7b0DJsa8x+N8p8i91/Rr0vK/J/KzcsFhvM/LS5Qid0c+ZuU/Tim8D/h"
    "n5sPDOd/FPwSMDXJf7zSxVQK/5+S+efnAcP5H0Ubjzb/Y/5mxWsTFP7H/PPy8wuA4fyPssl0vf/jtytfhqHM/1/zCvKB4fyP"
    "wi2j+vxT7IZT+J/wL0AVoD//o/AXsc3/NJsJFP7H+S/I/wINgP78j9J1RZm/mWZ1kcL/hH9BITCc/1G63G/G/qc6TkGZ/y8K"
    "CguA4fyn4nUt1H8T1eKocv/nEf6FqAL05z8V77jEJx6l20ug8D/hjwdAf/5T+eJ0RibdfiaF/wn/wtPAcP5N8WMpZNIlSEeZ"
    "/8LCor8Bw/lPxVR1WXQJ0lP4X+ZfdLoIGM5/Kt+1MNMd6TJQ+F/mj0YADOc/lfdKonsEBAr/4/yfLio6AwznP5W/Wyn3M0W6"
    "/Bei/v8dGM7/K38yKc9UmBXM/+3zX3TmzBlgOf+vyVkP9AjQ+J/wP4sixHD+X6OdbpHG/4T/mWJgOf9s0uSwhG47jf8J/+J/"
    "ANP5f01KIFL5H/M/W1yMKsBy/r+rBk+BfjuV/88UYf7/QgNgOv+vwYEVic7/OP+onQfG8/9G9QNE5/9imf/5fwLr91+Cuv0X"
    "aP1/Vub/b1QBxu+/uql67sxA7X/C//w5YP7+q6eKNRDiqf1P+J+/CG58/6LW4UWdyOB/zP/i+YvnwJ3vvyRVYmQwsfif8L9Y"
    "Au59/yW6/U7WS+lM/sf5LzlXcgHc/P7LJLpVBYNoTmTzP+Ffchnc//7LLBoFweB030tvcN0EwSiZ6ef/xXb5L7lw+QKo9v2v"
    "EynpzfTnf1yt/zjLf8nly7gCKn3/+/wADGaG8z9K/V8i8//PJVDt+9/nIiSE0Jz/ZMk/aldBte9/HX0k0J9/o/H/ZcT/6qWr"
    "l0Ct739DHCdnlOc/af1P+F9BFVDp+1+HX/qSlTH/Sv2P848qcAXU+v5XarpFRn3+kyX/qF0Dtb7/lZr0X9X8O/U/zv+1K2VX"
    "QK37H0T7TVar2/5XkH/UykrLQK37HwT7/reC/wn/slJQ6/4HofH11Xj+P1k7/+P8l5aVlYNa9z/oG15freN/zL+8tLwU1Lr/"
    "wfYeE2Jbyf84/2Xl18tBpfsfbO8xMbS1/I/zX1568zqodP8DeY9Jsa3m/2sy//KboNL9D5Ks/9DW83+5zB9VQKX7fyTc/9hW"
    "9D/m/+XNG7gCqtz/IyL9h7am/wn/mzdApft/jHoT3fdf7vr/+peY/43boNL9P6I5tHX9j/nfvnH7Bmh9/49W/sf8b97+L66A"
    "tvf/aOV/wv/eLdD6/h+t/I/zf+v2rXug9f0/Wvmf8EcV0Or+N7XXfxz9j/N/696du6DV/W9a+x/zv3/r4R3Q6v43rf2P83/n"
    "/t2HoNX9b1r7H+f/4Z2Hd4FX/xP+Dx4Ar/6/L/P/6gHw6n+Z/8MHXwGv/if8UQX+z/7PZ/U/4f/oEfDqf9R79Pf1I1DF/8mt"
    "73/C/9HXwKv/CX9UAV79T/hXVACv/pf5VzypAF79T/hXPAFe/Y/z/wRXgLf5f1P+jx8Dr/7H+X9S8fQx8Db/b8r/cSXw6n/C"
    "H1WAV//L/J9WVgKv/n+C6D+tfFYJvPof5x+1KuDV/zj/z3AFeJv/2+e/sqqqCnj1P87/s6rqKuBt/m+ff9SqgVf/4/xX4wrw"
    "6n/Cv7oaePU/zn91dU018Op/wr+6Bnj1P+GPKsCr/wn/mhrg1f8y/5raGuBt/t+Uf00t8Op/nP/amtpa4NX/hD8aAK/+x/mv"
    "ra1DFeDU/4R/bR3w6n/CH1WAl/UfZ/mvraurA179L/PHA+DV/4Q/rgCn/if88QA49b+t/3XAq//r6gfAq//r2/8AVuziYdQK"
    "GG0AAAAASUVORK5CYII="
)
_ICON_180 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAMAAAAKE/YAAAADAFBMVEX////2+vnW6+Wg0sSDw7FltJ0zpIQ6lXsckXACl2wC"
    "lWsClGsClGoCk2oCk2kCkmkCkWkCkWgCkGgCkGcCj2cCjmYCjWYCjWUCjGUCi2QCimQCimMCiWMCiWICiGICiGECh2ICh2EC"
    "hmEChmABrHwBqnoBqXkBqHkBp3gBpncBpXYBpHYBpHUBo3UBonUBonQBoXQBoXMBoHMBn3MBn3IBnnIBnnEBnXEBnXABnHAB"
    "m3ABm28Bmm8Bmm4BmW4BmW0BmG4BmG0Bl20Bl2wBlmwBlmsBlWsBlGsBlGoBk2oBk2kBkmkBkWkBkWgBkGgBkGcBj2cBj2YB"
    "jmYBjWYBjWUBjGUBjGQBi2QBimMBiWMBiWIBiGIBh2EBhmEBhmAAr30ArXwArHsAq3sAqnoAqXkAqHkAp3gAp3cApncApXYA"
    "pHYAo3UAonQAoXMAoHMAn3IAnnEAnXEAnHAAmm4RgGEDgFwDflsDfVoDfFoDfFkDe1kChWAChV8ChF8Cg18Cg14Cgl4Cgl0C"
    "gV0CgVwCgFwCf1wCf1sCflsCfloCfVoCfFoCfFkCe1kCe1gBhWABhF8Bg14Bgl0BgV0NeFoDelgDeVgDeVcDeFcDeFYDd1YD"
    "d1UDdlUCelgCeVcCeFcCeFYCd1YCd1UCdlUKdFYDdVUDdVQDdFQDdFMDc1MDclMDclICdVUCdVQCdFQCdFMCc1MCc1ICclID"
    "cVIDcVEEcFEDcFECcVICcVECcFECcFADb1ACb1ADblADbk8Cbk8DbU8DbU4CbU8DbE4CbE4Da04Da00Ca00Dak0DakwCak0D"
    "aUwDaUsEaEsDaEsCaUwEZ0sDZ0sDZ0oEZkoDZkoDZkkEZUkDZUkEZEgDZEkDZEgEY0cDY0gDY0cEYkcDYkcDYkYEYUYDYUYE"
    "YEUDYEYDYEUEX0UDX0UDX0QEXkQDXkQEXUMDXUMEXEMDXEMDXEIEW0IDW0IEWkEDWkEEWUEDWUAEWEAEWD8DWD8EVz8DVz8E"
    "Vj4DVj4EVT4EVD0EUzwEUjtlgGJBAAAMY0lEQVR42tWciVtU1xmHv1nvGGtNrFYRpUVM3GokxCUqoUUtLhShLlWrMbEudYkm"
    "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"
)

ICONS = {
    "/icon-192.png": _ICON_192,
    "/icon-512.png": _ICON_512,
    "/icon-maskable-512.png": _ICON_512,
    "/apple-touch-icon.png": _ICON_180,
    "/favicon.ico": _ICON_192,
}

MANIFEST_JSON = json.dumps({
    "id": "/",
    "name": "المساعد الذكي",
    "short_name": "المساعد الذكي",
    "description": "مساعد ذكي للموارد البشرية وسوق الوظائف والمهارات، مدعوم بنموذج Gemini من Google",
    "lang": "ar",
    "dir": "rtl",
    "start_url": "/?source=app",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    "background_color": "#0a1511",
    "theme_color": "#0a1511",
    "categories": ["productivity", "business", "education"],
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}, ensure_ascii=False)

# The build id changes whenever the page changes, so installed copies pick up new versions.
BUILD_ID = hashlib.sha1(PAGE.encode("utf-8")).hexdigest()[:10]

SERVICE_WORKER = r"""
// Service worker: keeps the app shell so the installed app opens instantly (even while the free
// server is still waking up). Chat requests and /health are never cached.
var CACHE = 'assistant-__BUILD__';
var SHELL = ['/', '/manifest.webmanifest', '/icon-192.png'];
self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(SHELL); }).then(function () { return self.skipWaiting(); }));
});
self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
  var r = e.request;
  if (r.method !== 'GET') { return; }
  var u = new URL(r.url);
  if (u.origin !== self.location.origin) { return; }
  if (u.pathname === '/health' || u.pathname === '/chat' || u.pathname === '/sw.js') { return; }
  if (r.mode === 'navigate') {
    // show the saved page at once, refresh it in the background (this also wakes the server)
    e.respondWith(caches.open(CACHE).then(function (c) {
      return c.match('/').then(function (cached) {
        var net = fetch(r).then(function (res) { if (res && res.ok) { c.put('/', res.clone()); } return res; }).catch(function () { return null; });
        if (cached) { e.waitUntil(net); return cached; }
        return net.then(function (res) { return res || new Response('Offline', {status: 503, headers: {'Content-Type': 'text/plain'}}); });
      });
    }));
    return;
  }
  e.respondWith(caches.match(r).then(function (hit) { return hit || fetch(r); }));
});
""".replace("__BUILD__", BUILD_ID)


# ------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "AIAssistant/2.0"

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        headers = {"Cache-Control": "no-store"}
        headers.update(extra or {})
        self.send_header("X-Content-Type-Options", "nosniff")
        # Embedding in Power BI: send NO X-Frame-Options and NO frame-ancestors header at all.
        # (frame-ancestors * would still block about:blank / srcdoc parents.)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        for k, v in headers.items():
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
        elif path == "/manifest.webmanifest":
            self._send(200, MANIFEST_JSON, "application/manifest+json; charset=utf-8", {"Cache-Control": "no-cache"})
        elif path == "/sw.js":
            self._send(200, SERVICE_WORKER, "application/javascript; charset=utf-8", {"Cache-Control": "no-cache"})
        elif path in ICONS:
            self._send(200, ICONS[path], "image/png", {"Cache-Control": "public, max-age=86400"})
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
