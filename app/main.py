"""交换机故障本地留存网页（单进程）。

网关与中心失联期间，值班员用本页录入设备号+故障摘要（合计 ≤ 1 KiB），
日志从 1 连续编号，仅开放最近 64 条续读；翻页时填最后读到的序号，
响应按同一窗口返回记录并标出因覆盖漏掉的序号区间。

观察轮次
--------
换完交换机后，值班员在本页填设备号开启一轮观察，交班时手动结束：
* 开启/结束各记下当时最后一个已提交日志序号（start_seq / end_seq）；
* 观察中可实时查起点之后该设备首条故障的序号和摘要；
* 结束时只看截至终点的日志并固定结论，未找到显示「未见故障」；
* 结论快照随轮次落盘，原日志滚出最近 64 条后仍可复查；
* 网关只保留最近一轮，当前一轮结束后才能另开；重启后可接着观察或复查。
"""

import os

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from logstore import LogStore, MAX_FIELD_BYTES, WINDOW
from watch import WatchStore, WatchError, WatchConflict

DATA_DIR = os.environ.get("DATA_DIR", "./data")

store = LogStore(DATA_DIR)
watch = WatchStore(DATA_DIR)
app = FastAPI(title="交换机故障本地留存")


class FaultIn(BaseModel):
    device: str
    summary: str


class WatchIn(BaseModel):
    device: str = ""


@app.post("/faults")
def add_fault(f: FaultIn):
    device = f.device.strip()
    summary = f.summary.strip()
    if not device or not summary:
        return JSONResponse(status_code=422,
                            content={"error": "设备号和故障摘要都不能为空"})
    n = len(device.encode("utf-8")) + len(summary.encode("utf-8"))
    if n > MAX_FIELD_BYTES:
        return JSONResponse(status_code=422,
                            content={"error": f"设备号+故障摘要合计 {n} 字节，"
                                              f"超过 1 KiB（{MAX_FIELD_BYTES} 字节）上限"})
    try:
        seq = store.append(device, summary)
    except (OSError, ValueError) as e:
        # 追加失败：元数据未提交，原窗口保持不变
        return JSONResponse(status_code=500,
                            content={"error": "追加失败，原窗口未变", "detail": str(e)})
    return {"seq": seq}


@app.get("/faults")
def read_faults(after: int = 0, limit: int = 16):
    return store.read_page(after, limit)


# ---------- 观察轮次 ----------

@app.post("/watch/start")
def watch_start(w: WatchIn):
    device = w.device.strip()
    if not device:
        return JSONResponse(status_code=422,
                            content={"error": "设备号不能为空"})
    if len(device.encode("utf-8")) > MAX_FIELD_BYTES:
        return JSONResponse(status_code=422,
                            content={"error": f"设备号超过 {MAX_FIELD_BYTES} 字节上限"})
    try:
        rec = watch.start(device, store.last_committed_seq())
    except WatchConflict as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    except WatchError as e:
        # 保存失败：磁盘上的轮次状态保持开启前不变
        return JSONResponse(status_code=500,
                            content={"error": "开启观察失败，已保留此前状态",
                                     "detail": str(e)})
    return {"ok": True, "watch": watch.view(store)}


@app.post("/watch/end")
def watch_end():
    try:
        watch.end(store)
    except WatchConflict as e:
        return JSONResponse(status_code=409, content={"error": str(e)})
    except WatchError as e:
        # 保存失败：轮次仍为进行中，可重试结束
        return JSONResponse(status_code=500,
                            content={"error": "结束观察失败，已保留此前状态",
                                     "detail": str(e)})
    return {"ok": True, "watch": watch.view(store)}


@app.get("/watch")
def watch_view():
    try:
        return watch.view(store)
    except WatchError as e:
        return JSONResponse(status_code=500,
                            content={"error": "读取观察数据失败", "detail": str(e)})


@app.get("/stats")
def stats():
    return watch.augment_stats(store.stats())


@app.get("/healthz")
def healthz():
    return {"ok": True}


INDEX_HTML = """<!doctype html>
<html lang=zh><meta charset=utf-8><title>交换机故障本地留存</title>
<style>
body{font-family:system-ui,sans-serif;max-width:920px;margin:1em auto;padding:0 1em}
input,textarea{width:100%;box-sizing:border-box;margin:.2em 0}
table{border-collapse:collapse;width:100%;margin-top:.5em}
td,th{border:1px solid #ccc;padding:4px 8px;text-align:left;font-size:14px}
.miss{color:#b00020;font-weight:bold}
.ok{color:#080}
button{padding:.3em 1em}
.num{width:7em}
.panel{border:1px solid #88a;border-radius:6px;padding:.6em 1em;margin:1em 0;background:#f7f9ff}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:13px;font-weight:bold}
.b-active{background:#ffe9b3;color:#8a5a00}
.b-finished{background:#d8f0d8;color:#1a6b1a}
.b-idle{background:#e6e6e6;color:#555}
.seq{font-weight:bold;color:#04568c}
</style>
<h1>交换机故障本地留存（网关离线可用）</h1>

<div class=panel>
<h2 style="margin:.2em 0">交换机观察轮次</h2>
<div id=wbox>加载中…</div>
<div id=wmsg class=miss></div>
</div>

<h2>录入故障</h2>
<label>设备号 <input id=d maxlength=120 placeholder="如 SW-3F-07"></label>
<label>故障摘要 <textarea id=s rows=3 placeholder="故障现象简述"></textarea></label>
<div><span id=cnt>0</span>/1024 字节（设备号+摘要合计）
<button onclick=add()>提交</button> <span id=msg></span></div>

<h2>续读日志（仅最近 """ + str(WINDOW) + """ 条可续读）</h2>
最后读到的序号 <input id=a class=num type=number value=0 min=0>
每页 <input id=l class=num type=number value=16 min=1 max=64 style="width:5em">
<button onclick=page()>读取</button>
<button onclick="a.value=next;page()">下一页 →</button>
<div id=win></div>
<div id=missed class=miss></div>
<table><thead><tr><th>序号</th><th>时间</th><th>设备号</th><th>故障摘要</th></tr></thead>
<tbody id=tb></tbody></table>

<script>
const enc = new TextEncoder();
let next = 0;
const $ = id => document.getElementById(id);
function cnt(){ $('cnt').textContent = enc.encode(d.value).length + enc.encode(s.value).length; }
d.oninput = s.oninput = cnt;
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}

async function add(){
  msg.textContent = '';
  const r = await fetch('/faults', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({device:d.value, summary:s.value})});
  const j = await r.json();
  if(r.ok){ msg.className='ok'; msg.textContent='已记录，序号 '+j.seq; s.value=''; cnt(); page(); loadWatch(); }
  else { msg.className='miss'; msg.textContent=j.error||('错误 '+r.status); }
}

async function page(){
  const r = await fetch('/faults?after='+encodeURIComponent(a.value)+'&limit='+encodeURIComponent(l.value));
  const j = await r.json();
  next = j.next_after;
  win.textContent = '当前窗口：['+j.window[0]+', '+j.window[1]+']　本页 '+j.entries.length+' 条';
  missed.textContent = j.missed.length
    ? '因覆盖漏掉的序号区间：'+j.missed.map(m=>m[0]+'–'+m[1]).join('，') : '';
  tb.innerHTML = j.entries.map(e=>'<tr><td>'+e.seq+'</td><td>'+
    (e.corrupt?'(损坏)':new Date(e.ts*1000).toLocaleString())+'</td><td>'+
    esc(e.device||'')+'</td><td>'+esc(e.summary||'')+'</td></tr>').join('');
}

// ---------- 观察轮次 ----------
async function watchPost(path, body){
  wmsg.textContent = '';
  const r = await fetch(path, {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})});
  const j = await r.json();
  if(!r.ok){ wmsg.className='miss'; wmsg.textContent=j.error||('错误 '+r.status); }
  loadWatch();
}
function startWatch(){ watchPost('/watch/start', {device: wd.value}); }
function endWatch(){ watchPost('/watch/end'); }

async function loadWatch(){
  const oldWd = document.getElementById('wd');
  const savedDevice = oldWd ? oldWd.value : '';   // 轮询刷新不丢掉正在输入的设备号
  const r = await fetch('/watch');
  const j = await r.json();
  if(!r.ok){ wbox.innerHTML = '<span class=miss>'+esc(j.error||('错误 '+r.status))+'</span>'; return; }
  wmsg.textContent = '';
  let h = '';
  if(j.state === 'idle'){
    h += '<p><span class="badge b-idle">未开启</span>　当前没有观察轮次，结束上一轮后可另开新轮。</p>'
      + '<label>观察设备号 <input id=wd maxlength=120 style="max-width:18em" placeholder="如 SW-3F-07"></label>'
      + '<button onclick=startWatch()>开启观察</button>';
  } else if(j.state === 'active'){
    h += '<p><span class="badge b-active">观察中</span>　设备：<b>'+esc(j.device)+'</b></p>'
      + '<p>起点序号（开启时最后已提交）：<span class=seq>'+j.start_seq+'</span>'
      + '　当前最后已提交：<span class=seq>'+j.last_seq+'</span></p>';
    if(j.first_fault){
      h += '<p>起点之后该设备首条故障：序号 <span class=seq>'+j.first_fault.seq+'</span>'
        + '（'+new Date(j.first_fault.ts*1000).toLocaleString()+'）<br>摘要：'+esc(j.first_fault.summary)+'</p>';
    } else {
      h += '<p>起点之后暂未查到该设备故障。</p>';
    }
    h += '<button onclick=endWatch()>结束本轮观察（交班）</button>';
  } else {
    h += '<p><span class="badge b-finished">已结束</span>　设备：<b>'+esc(j.device)+'</b></p>'
      + '<p>起点序号：<span class=seq>'+j.start_seq+'</span>　'
      + '终点序号（结束时最后已提交）：<span class=seq>'+j.end_seq+'</span></p>';
    if(j.result){
      h += '<p>固定结论：区间内首条故障序号 <span class=seq>'+j.result.seq+'</span><br>摘要：'+esc(j.result.summary)+'</p>';
    } else {
      h += '<p>固定结论：<b>未见故障</b>（截至终点序号 '+j.end_seq+'）</p>';
    }
    h += '<p>网关只保留最近一轮；可开启下一轮观察。</p>'
      + '<label>下一轮观察设备号 <input id=wd maxlength=120 style="max-width:18em" placeholder="如 SW-3F-07"></label>'
      + '<button onclick=startWatch()>开启新一轮观察</button>';
  }
  wbox.innerHTML = h;
  const newWd = document.getElementById('wd');
  if(newWd && savedDevice) newWd.value = savedDevice;
}
setInterval(loadWatch, 3000);   // 观察中自动刷新首条故障与最新序号
loadWatch();
page();
</script>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML
