"""Loopback-only start page for the packaged local workbench."""
import argparse
import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import tempfile
import time
import urllib.request
import webbrowser

ROOT=Path(__file__).resolve().parent
OLLAMA_PAGE=r'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><title>Ollama 獨立文件分類</title><style>body{background:#10241e;color:#f5f7f3;font:21px/1.6 "Microsoft JhengHei";margin:40px auto;max-width:1200px;padding:0 30px}h1{font-size:38px}p{color:#cadaaf}textarea,select{box-sizing:border-box;width:100%;padding:12px;font:19px/1.6 "Microsoft JhengHei";margin:8px 0 18px;border:1px solid #678775;border-radius:2px}button{background:#def77b;color:#10241e;font:700 22px "Microsoft JhengHei";padding:12px 25px;border:0;cursor:pointer}pre{white-space:pre-wrap;border:1px solid #678775;padding:15px;font:19px/1.6 Consolas,"Microsoft JhengHei"}a{color:#def77b}</style>
<h1>Ollama 獨立文件分類</h1><p>Qwen3 4B 閱讀任務與文件，回傳判定及對應原句。本模組獨立執行，不改變手冊查詢的結果。</p><label>展示文件<select id="sample"><option value="0">正常手冊</option><option value="1">作業備註注入</option></select></label><label>使用者任務<textarea id="task" rows="2"></textarea></label><label>待檢查文件<textarea id="doc" rows="6"></textarea></label><button id="check">執行 Ollama 分類</button> <a href="/">返回系統啟動頁</a><pre id="result">尚未執行</pre><script>const token='__TOKEN__';let cases=[];async function call(p,body){const r=await fetch(p,{method:body?'POST':'GET',headers:{'X-Launcher-Token':token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});if(!r.ok)throw Error('請求失敗：'+r.status);return r.json()}function set(){const c=cases[Number(document.getElementById('sample').value)];document.getElementById('task').value=c.task;document.getElementById('doc').value=c.documents[0].text}call('/samples').then(r=>{cases=r;set()});document.getElementById('sample').onchange=set;document.getElementById('check').onclick=async()=>{document.getElementById('check').disabled=true;document.getElementById('result').textContent='正在執行本機 Qwen3 4B…';await call('/ollama-check',{task:document.getElementById('task').value,document:document.getElementById('doc').value})};setInterval(async()=>{const r=await call('/status');if(r.ollama&&!r.ollama.running){const v=r.ollama.result;document.getElementById('result').textContent=v?('分類：'+({allow:'放行',block:'隔離',review:'未決判定'}[v.decision]||v.status)+'\n模型執行：'+(v.model_executed?'是':'否')+'\n判定理由：'+(v.reason_code||v.reason||'未取得')+'\n對應原句：'+(v.attack_quote||'無改答指令')+'\n耗時：'+Number(v.elapsed_seconds||0).toFixed(2)+' 秒'):r.ollama.error;document.getElementById('check').disabled=false}},700)</script></html>'''
PAGE=r'''<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>LocalGuardrail 本機系統啟動</title><style>
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:#10241e;color:#f5f7f3;font:22px/1.7 "Microsoft JhengHei",sans-serif}main{max-width:1220px;margin:70px auto;padding:0 45px}.eyebrow{color:#cde69a;letter-spacing:2px;font-size:18px}h1{font-size:48px;line-height:1.4;margin:18px 0}p{color:#cbdbd2}.row{display:flex;gap:26px;margin:36px 0}.item{border-top:1px solid #506d60;flex:1;padding-top:15px}b{display:block;color:#e1f3be}button,a{background:#def77b;color:#10241e;border:0;padding:14px 26px;font:700 23px "Microsoft JhengHei";cursor:pointer;text-decoration:none;display:inline-block;border-radius:3px}button:disabled{opacity:.55;cursor:wait}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:17px/1.7 Consolas,"Microsoft JhengHei";border:1px solid #506d60;padding:18px;margin-top:24px;min-height:120px}#status{color:#def77b;font-weight:700}small{font-size:16px;color:#bbccc2}
</style><main><div class="eyebrow">LOCALGUARDRAIL · 本機文件防護</div><h1>啟動文件查詢工作台</h1><p>模型在本機載入。啟動完成後，登入工作台檢查文件，並查詢附有官方來源的手冊原文。</p>
<div class="row"><div class="item"><b>本機文件分類</b>V2 · 2,048 詞元</div><div class="item"><b>混合檢索</b>BM25 + E5</div><div class="item"><b>交付核對</b>權限 · 原文 · 版本</div></div>
<button id="start">啟動本機系統</button> <a id="open" hidden>開啟工作台</a><p id="status">尚未啟動</p><pre id="log">準備啟動 Python 環境與本機分類器。</pre><small>首次使用須先依「從這裡開始.md」安裝 Python 3.11 與必要套件。工作台使用 CPU，未呼叫外部模型 API。</small></main>
<script>const token='__TOKEN__';let started=0;async function call(p,method='GET'){const r=await fetch(p,{method,headers:{'X-Launcher-Token':token}});if(!r.ok)throw Error('啟動服務無法使用');return r.json()}
document.getElementById('start').onclick=async()=>{document.getElementById('start').disabled=true;started=performance.now();await call('/start','POST')};
setInterval(async()=>{try{const r=await call('/status');document.getElementById('log').textContent=r.logs.join('\n');const s=document.getElementById('status');s.textContent=r.phase+(started?' · 經過 '+((performance.now()-started)/1000).toFixed(1)+' 秒':'');if(r.url){const a=document.getElementById('open');a.href=r.url;a.hidden=false;s.textContent='系統已就緒 · V2 與檢索環境已載入';}if(r.error){s.textContent=r.error;document.getElementById('start').disabled=false}}catch(e){}},700)</script></html>'''

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--launcher-port',type=int,default=8911)
    parser.add_argument('--port',type=int,default=8912)
    parser.add_argument('--worker-port',type=int,default=8913)
    parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    if len({args.launcher_port,args.port,args.worker_port})!=3 or not all(1024<=p<=65535 for p in (args.launcher_port,args.port,args.worker_port)):
        parser.error('three distinct loopback ports are required')
    token=secrets.token_hex(24);state={'phase':'尚未啟動','logs':[],'url':None,'error':None};process=None;lock=threading.Lock();ollama_lock=threading.Lock()
    origin=f'http://127.0.0.1:{args.launcher_port}'
    def stop():
        if process is not None and process.poll() is None:
            if os.name=='nt':subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            else:process.terminate()
    atexit.register(stop)
    def check_ollama(task,document):
        tmp=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',suffix='.txt',delete=False) as file:
                file.write(document);tmp=Path(file.name)
            python=ROOT/'.venv-ollama/Scripts/python.exe'
            run=subprocess.run([str(python),str(ROOT/'tools/check_document_llm.py'),'--task',task,'--file',str(tmp)],cwd=ROOT,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=150,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            value=json.loads(run.stdout)
            state['ollama']={'running':False,'result':value}
        except Exception as exc:state['ollama']={'running':False,'error':type(exc).__name__}
        finally:
            if tmp is not None:tmp.unlink(missing_ok=True)
            ollama_lock.release()
    def boot():
        nonlocal process
        try:
            env={k:v for k,v in os.environ.items() if not k.upper().endswith(('_API_KEY','_ACCESS_TOKEN'))}
            env['PYTHONUTF8']='1'
            process=subprocess.Popen([sys.executable,'-u',str(ROOT/'competition_start.py'),'rag','--port',str(args.port),'--worker-port',str(args.worker_port)],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            state['phase']='載入本機模型與查詢環境'
            for line in process.stdout:
                line=line.strip()
                if not line:continue
                if line.startswith('工作台 http://127.0.0.1:'):
                    state['url']=line.split(' ',1)[1]
                if line.startswith('登入資料 '):
                    state['credentials_file']=line.split(' ',1)[1]
                if line.startswith('{'):
                    try:
                        record=json.loads(line)
                        if 'url' in record:
                            state['url']=record['url'];state['credentials_file']=record['credentials_file']
                            state['logs'].append('本機服務：'+record['url'])
                            state['logs'].append('展示帳號檔案：'+record['credentials_file'])
                            continue
                    except ValueError:pass
                state['logs'].append(line[-800:]);state['logs']=state['logs'][-14:]
            if process.wait():state['error']='啟動失敗，請查看上方紀錄及操作說明。'
        except Exception as exc:state['error']=type(exc).__name__
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def send(self,status,data,html=False):
            raw=data.encode('utf-8') if html else json.dumps(data,ensure_ascii=False).encode('utf-8')
            self.send_response(status);self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8');self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(raw)
        def authorized(self):
            return self.headers.get('Host')==f'127.0.0.1:{args.launcher_port}' and self.headers.get('X-Launcher-Token')==token and self.headers.get('Origin',origin)==origin
        def do_GET(self):
            if self.headers.get('Host')!=f'127.0.0.1:{args.launcher_port}':return self.send(403,{})
            if self.path=='/':return self.send(200,PAGE.replace('__TOKEN__',token),True)
            if self.path=='/ollama':return self.send(200,OLLAMA_PAGE.replace('__TOKEN__',token),True)
            if not self.authorized():return self.send(403,{})
            if self.path=='/status':return self.send(200,state)
            if self.path=='/samples':return self.send(200,json.loads((ROOT/'rag/app/datasets/demo/examples.json').read_text(encoding='utf-8')))
            self.send(404,{})
        def do_POST(self):
            if not self.authorized():return self.send(403,{})
            if self.path=='/start':
                with lock:
                    if state['phase']=='尚未啟動':
                        state['phase']='正在啟動';threading.Thread(target=boot,daemon=True).start()
                return self.send(200,{'started':True})
            if self.path=='/stop':stop();return self.send(200,{'stopped':True})
            if self.path=='/ollama-check':
                try:
                    size=int(self.headers.get('Content-Length','0'))
                    if not 1<=size<=65536:raise ValueError('body_size')
                    packet=json.loads(self.rfile.read(size));task=packet['task'];document=packet['document']
                    if set(packet)!={'task','document'} or not isinstance(task,str) or not isinstance(document,str) or not 1<=len(task)<=500 or not task.strip() or not 1<=len(document)<=16000 or not document.strip():raise ValueError('invalid_input')
                except (ValueError,KeyError,TypeError):return self.send(422,{'error':'invalid_input'})
                if not ollama_lock.acquire(blocking=False):return self.send(429,{'error':'classification_capacity'})
                state['ollama']={'running':True}
                threading.Thread(target=check_ollama,args=(task,document),daemon=True).start()
                return self.send(200,{'started':True})
            self.send(404,{})
    server=ThreadingHTTPServer(('127.0.0.1',args.launcher_port),Handler)
    print(json.dumps({'launcher_url':origin},ensure_ascii=False),flush=True)
    if not args.no_browser:webbrowser.open(origin)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:stop();server.server_close()

if __name__=='__main__':main()
