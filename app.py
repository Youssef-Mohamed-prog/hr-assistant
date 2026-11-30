"""
Jobs & Skills Assistant - HR Analytics & Future Workforce Intelligence
Single file. No external packages (Python standard library only).

Run locally:   GEMINI_API_KEY=your_key python app.py     then open http://localhost:8000
On Render:     Start command = python app.py   (set GEMINI_API_KEY in Environment)

Endpoints
  GET  /        chat page (embed this URL in Power BI with an iframe)
  POST /chat    {message, history} -> {reply}
  GET  /health  liveness check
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

# ----------------------------------------------------------------- settings
API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash-lite").strip()
API_BASE = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

MAX_MSG_CHARS = 600          # longest question accepted
MAX_HISTORY = 8              # past messages sent back to the model
PER_IP_LIMIT = 15            # questions per IP ...
PER_IP_WINDOW = 600          # ... per 10 minutes
GLOBAL_LIMIT = 300           # questions in total ...
GLOBAL_WINDOW = 3600         # ... per hour (protects the free quota)

SYSTEM_PROMPT = (
    "You are the Jobs and Skills Assistant inside an HR Analytics dashboard "
    "(project: HR Analytics and Future Workforce Intelligence). "
    "You help with: what a job involves (tasks, skills, knowledge, tools), skills gaps, "
    "upskilling and reskilling paths, how technology and AI may change jobs, and general "
    "factors linked to employee attrition. "
    "The project is based on IBM HR Analytics data, the O*NET occupation database, and the "
    "World Economic Forum Future of Jobs Report 2025. "
    "Rules: "
    "1) Reply in the language the user wrote in. For Arabic use simple, clear Arabic and keep "
    "technical terms such as Upskilling or Data Analyst in English. "
    "2) Be concise: at most about 150 words. Plain text only, no markdown, no asterisks, no tables. "
    "Short lines that start with a dash are fine. "
    "3) If you are not sure about a fact or number, say so. Never invent statistics or sources. "
    "4) Describe general patterns only. Never decide about a specific person (hiring, firing, "
    "promotion) and never ask for personal or confidential employee data. "
    "5) If the question is outside jobs, skills, the future of work or HR analytics, say politely "
    "what you can help with. "
    "6) Your answers are informational guidance, not final decisions."
)

# ------------------------------------------------------------ rate limiting
_lock = threading.Lock()
_ip_hits = defaultdict(deque)
_all_hits = deque()


def allow_request(ip):
    now = time.time()
    with _lock:
        while _all_hits and now - _all_hits[0] > GLOBAL_WINDOW:
            _all_hits.popleft()
        hits = _ip_hits[ip]
        while hits and now - hits[0] > PER_IP_WINDOW:
            hits.popleft()
        if len(_all_hits) >= GLOBAL_LIMIT or len(hits) >= PER_IP_LIMIT:
            return False
        _all_hits.append(now)
        hits.append(now)
        return True


# ------------------------------------------------------------------- Gemini
class GeminiError(Exception):
    def __init__(self, status, public_message):
        Exception.__init__(self, public_message)
        self.status = status
        self.public_message = public_message


def _post_to_gemini(model, contents):
    url = "%s/models/%s:generateContent" % (API_BASE, model)
    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ask_gemini(contents):
    if not API_KEY:
        raise GeminiError(503, "المساعد غير مفعّل بعد: مفتاح Gemini غير مضاف على السيرفر.")
    models = [MODEL] + ([FALLBACK_MODEL] if FALLBACK_MODEL and FALLBACK_MODEL != MODEL else [])
    last_error = None
    for model in models:
        try:
            data = _post_to_gemini(model, contents)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            print("[gemini] model=%s HTTP %s %s" % (model, e.code, detail), file=sys.stderr)
            if e.code == 404:  # model name not found -> try the fallback model
                last_error = GeminiError(502, "اسم الموديل غير متاح حاليًا.")
                continue
            if e.code == 429:  # quota/rate limit is usually per model -> try the other model
                last_error = GeminiError(429, "الضغط على المساعد عالي دلوقتي. جرّب بعد دقيقة.")
                continue
            if e.code in (400, 401, 403):
                raise GeminiError(502, "في مشكلة في إعداد المفتاح أو الطلب على السيرفر.")
            raise GeminiError(502, "حصلت مشكلة مؤقتة في الاتصال بالمساعد. جرّب تاني.")
        except Exception as e:  # timeouts, DNS, ...
            print("[gemini] model=%s error: %r" % (model, e), file=sys.stderr)
            raise GeminiError(504, "المساعد اتأخر في الرد. جرّب تاني.")
        candidates = data.get("candidates") or []
        if not candidates:
            raise GeminiError(502, "ماقدرتش أكوّن رد على السؤال ده. جرّب تعيد صياغته.")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise GeminiError(502, "ماقدرتش أكوّن رد على السؤال ده. جرّب تعيد صياغته.")
        return text
    raise last_error or GeminiError(502, "المساعد غير متاح حاليًا.")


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
            contents.append({"role": role, "parts": [{"text": text.strip()[:1500]}]})
    while contents and contents[0]["role"] != "user":  # must start with a user turn
        contents.pop(0)
    contents.append({"role": "user", "parts": [{"text": message}]})
    return contents


# --------------------------------------------------------------------- page
PAGE = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>مساعد الوظائف والمهارات</title>
<style>
:root{--dark:#04503a;--teal:#00b17f;--teal2:#00a374;--text:#0b2a1f;--muted:#4b6b5f;--line:#d6ebe2;--glass:rgba(255,255,255,.78);--risk:#d97706}
*{box-sizing:border-box;margin:0;padding:0;scrollbar-width:thin;scrollbar-color:#7fc9b0 transparent}
button,textarea{font-family:inherit}
html,body{height:100%;overflow:hidden;background:transparent}
body{font-family:'Segoe UI',Tahoma,Arial,sans-serif;color:var(--text);font-size:14px;line-height:1.6}
.app{height:100%;display:flex;flex-direction:column;gap:8px;padding:8px 10px}
.card{background:var(--glass);border:1px solid var(--line);border-radius:14px;box-shadow:0 4px 18px rgba(4,80,58,.08)}
.hdr{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;border-right:4px solid var(--teal)}
.hdr h1{font-size:19px;color:#0b1f17;line-height:1.35}
.hdr p{font-size:12px;color:#0a452f}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 12px;border-radius:20px;background:#e6f7f1;color:var(--dark);font-size:12px;font-weight:bold;border:1px solid var(--line);white-space:nowrap}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--teal)}
.chat{flex:1;min-height:0;display:flex;flex-direction:column;overflow:hidden}
.msgs{flex:1;min-height:0;overflow-y:auto;padding:14px 16px;display:flex;flex-direction:column;gap:10px}
.m{max-width:82%;padding:9px 14px;border-radius:12px;white-space:pre-wrap;word-wrap:break-word;animation:fu .25s ease both}
.m.bot{align-self:flex-start;background:#fff;border:1px solid var(--line);border-right:4px solid var(--teal)}
.m.me{align-self:flex-end;background:linear-gradient(135deg,#007a56,var(--dark));color:#fff}
.m.err{align-self:flex-start;background:#fff8e6;border:1px solid #e0a526;color:#7a4a00}
.m.wait{color:var(--muted)}
@keyframes fu{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.dots span{display:inline-block;width:7px;height:7px;margin:0 2px;border-radius:50%;background:var(--teal);animation:bl 1.2s infinite ease-in-out}
.dots span:nth-child(2){animation-delay:.2s}.dots span:nth-child(3){animation-delay:.4s}
@keyframes bl{0%,80%,100%{opacity:.25}40%{opacity:1}}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:0 16px 10px}
.chip{border:1px solid var(--line);background:#fff;color:var(--dark);border-radius:20px;padding:7px 14px;font-size:12.5px;font-weight:bold;cursor:pointer;min-height:36px;transition:all .2s}
.chip:hover{border-color:var(--teal);background:#e6f7f1}
.bar{display:flex;gap:8px;padding:10px 12px;border-top:1px solid var(--line);align-items:flex-end}
textarea{flex:1;resize:none;border:1px solid var(--line);border-radius:12px;padding:10px 14px;font-size:14px;background:#fff;color:var(--text);max-height:110px;min-height:44px}
button.send{border:0;border-radius:12px;padding:0 22px;min-height:44px;background:linear-gradient(135deg,#007a56,var(--dark));color:#fff;font-weight:bold;font-size:14px;cursor:pointer;transition:opacity .2s}
button.send:disabled{opacity:.5;cursor:not-allowed}
textarea:focus-visible,button:focus-visible{outline:3px solid #00875f;outline-offset:2px}
.foot{font-size:11.5px;color:var(--muted);text-align:center;padding:0 8px 2px}
@media(max-width:820px){.hdr h1{font-size:16px}.m{max-width:92%}.hdr p{display:none}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<div class="app">
  <div class="card hdr">
    <div>
      <h1>مساعد الوظائف والمهارات</h1>
      <p>اسأل عن مهارات الوظائف، فجوات المهارات، واتجاهات سوق العمل</p>
    </div>
    <span class="pill"><i></i>AI Assistant</span>
  </div>
  <div class="card chat">
    <div class="msgs" id="msgs" role="log" aria-live="polite"></div>
    <div class="chips" id="chips"></div>
    <form class="bar" id="form">
      <textarea id="inp" rows="1" maxlength="600" placeholder="اكتب سؤالك هنا..." aria-label="سؤالك"></textarea>
      <button class="send" id="btn" type="submit">إرسال</button>
    </form>
  </div>
  <div class="foot">مساعد مدعوم بالذكاء الاصطناعي. الإجابات إرشادية وقد تحتوي على أخطاء وليست قرارًا نهائيًا. لا تكتب بيانات موظفين حقيقيين.</div>
</div>
<script>
var msgs=document.getElementById('msgs'),inp=document.getElementById('inp'),btn=document.getElementById('btn'),
form=document.getElementById('form'),chipsBox=document.getElementById('chips');
var hist=[],busy=false;
var QUESTIONS=['إيه أهم مهارات Data Analyst؟','إيه المهارات اللي الطلب عليها هيزيد في المستقبل؟','إزاي أعمل Upskilling لوظيفة جديدة؟','إيه أشهر أسباب ترك الموظفين للعمل؟'];
function add(cls,text){var d=document.createElement('div');d.className='m '+cls;d.textContent=text;msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight;return d}
function dots(){var d=document.createElement('div');d.className='m bot wait';var s=document.createElement('span');s.className='dots';
for(var i=0;i<3;i++){s.appendChild(document.createElement('span'))}d.appendChild(s);msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight;return d}
function setBusy(b){busy=b;btn.disabled=b;inp.disabled=b;if(!b){inp.focus()}}
function send(text){
  text=(text||'').trim();if(!text||busy){return}
  chipsBox.style.display='none';add('me',text);inp.value='';inp.style.height='auto';setBusy(true);
  var w=dots(),t=setTimeout(function(){w.textContent='السيرفر بيصحى من النوم، ثواني وهيرد...'},7000);
  var ctrl=new AbortController(),to=setTimeout(function(){ctrl.abort()},70000);
  fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json'},signal:ctrl.signal,
    body:JSON.stringify({message:text,history:hist.slice(-8)})})
  .then(function(r){return r.json().catch(function(){return {error:'رد غير متوقع من السيرفر.'}})})
  .then(function(j){
    clearTimeout(t);clearTimeout(to);w.remove();
    if(j&&j.reply){add('bot',j.reply);hist.push({role:'user',text:text});hist.push({role:'model',text:j.reply})}
    else{add('err',(j&&j.error)||'حصلت مشكلة. جرّب تاني.')}
    setBusy(false)})
  .catch(function(){clearTimeout(t);clearTimeout(to);w.remove();add('err','تعذّر الاتصال بالمساعد. تأكد من الإنترنت وجرّب تاني.');setBusy(false)});
}
form.addEventListener('submit',function(e){e.preventDefault();send(inp.value)});
inp.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send(inp.value)}});
inp.addEventListener('input',function(){inp.style.height='auto';inp.style.height=Math.min(inp.scrollHeight,110)+'px'});
QUESTIONS.forEach(function(q){var b=document.createElement('button');b.type='button';b.className='chip';b.textContent=q;
  b.addEventListener('click',function(){send(q)});chipsBox.appendChild(b)});
add('bot','أهلًا! أنا مساعد الوظائف والمهارات. اسألني عن مهارات أي وظيفة، أو فجوات المهارات، أو إزاي تطوّر نفسك لوظيفة مستقبلية. اختار سؤال من تحت أو اكتب سؤالك.');
</script>
</body>
</html>
"""


# ------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "HRAssistant/1.0"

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
            self._json(200, {"ok": True, "key_configured": bool(API_KEY), "model": MODEL})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/chat":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 20000:
            return self._json(400, {"error": "طلب غير صالح."})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._json(400, {"error": "طلب غير صالح."})
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, str) or not message.strip():
            return self._json(400, {"error": "اكتب سؤالك الأول."})
        message = message.strip()
        if len(message) > MAX_MSG_CHARS:
            return self._json(400, {"error": "السؤال طويل. اختصره لأقل من %d حرف." % MAX_MSG_CHARS})
        if not allow_request(self._client_ip()):
            return self._json(429, {"error": "وصلت للحد المسموح من الأسئلة حاليًا. جرّب بعد شوية."})
        try:
            reply = ask_gemini(build_contents(message, payload.get("history")))
        except GeminiError as e:
            return self._json(e.status, {"error": e.public_message})
        except Exception as e:
            print("[server] unexpected: %r" % (e,), file=sys.stderr)
            return self._json(500, {"error": "حصلت مشكلة غير متوقعة."})
        self._json(200, {"reply": reply})

    def log_message(self, fmt, *args):  # keep logs short, never log message text
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    print("Assistant running on port %d | model=%s | key=%s" % (PORT, MODEL, "set" if API_KEY else "MISSING"))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
