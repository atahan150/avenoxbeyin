"""Avenox stdio MCP. Yalnız istemci üstverisinden oturum, çalışma dizininden proje."""
import json, os, subprocess, sys
from pathlib import Path
BIN=Path(__file__).resolve().parent
sys.path.insert(0,str(BIN))
import araclar, baglam, kes
from istemci import D
from extras.bekci.portal import read,schema
TOOLS=[]
for _a in araclar.ARACLAR:
    TOOLS.append(schema(_a.ad,{f:'string' for f in _a.alanlar},_a.aciklama))
    if not _a.oturum_ister:TOOLS[-1]['annotations']={'readOnlyHint':True}

class Donuk(Exception):pass
class Sebep(Exception):pass
_ONEK='Hafıza önerisi kaydedilmedi:'

def call(params):
    name=params['name']
    args=params.get('arguments',{})
    arac=araclar.bul(name)
    if arac.alanlar==('konu',) and isinstance(args,dict) and set(args)=={'query'}:args={'konu':args['query']}
    if not isinstance(args,dict) or set(args)!=set(arac.alanlar): raise ValueError
    if not all(isinstance(v,str) and len(v)<=3000 for v in args.values()):raise ValueError
    env={k:v for k,v in os.environ.items() if k not in baglam._ENV.values()}
    if arac.oturum_ister:
        meta=params['_meta']
        client,_=baglam._parent()
        if client=='codex':
            sid=meta['threadId']
            source,_=baglam._source(client,sid,None)
            baglam.verify_codex(source,sid,Path.cwd())
            event=dict(session_id=sid,cwd=str(Path.cwd()))
        elif client=='agy':
            sid=meta['antigravity.google/conversation_id']
            if meta.get('antigravity.google/root_conversation_id')!=sid:raise ValueError
            stamp,cwd,source=baglam._exchange(baglam.workspace_key(sid,name))
            if not 0<=baglam.time.monotonic()-stamp<90 or cwd!=str(Path.cwd()):raise ValueError
            baglam._source(client,sid,source)
            event=dict(conversationId=sid,transcriptPath=source,cwd=cwd)
        else:raise ValueError
        baglam.capture(client,event)
        env[baglam._ENV[client]]=sid
    cmd=[sys.executable,'-IB',str(BIN/'hafiza'),arac.komut]
    if 'konu' in arac.alanlar:cmd.append(args['konu'])
    p=subprocess.run(cmd,input=json.dumps(args,ensure_ascii=False),text=True,capture_output=True,env=env,timeout=165)
    if p.returncode==2 and p.stdout.strip()==kes.DONDURMA_METNI:raise Donuk(kes.DONDURMA_METNI)
    err=p.stderr.strip() if isinstance(p.stderr,str) else ''
    if p.returncode==2 and err.startswith(_ONEK):raise Sebep(err.splitlines()[0])
    if p.returncode:raise ValueError
    return p.stdout.strip()

def main():
    os.umask(0o077)
    ready=False
    for raw in sys.stdin.buffer:
        if len(raw)>1048576:return
        packet=read(raw)
        if 'id' not in packet:
            if packet.get('method')=='notifications/initialized':ready=True
            continue
        response=dict(jsonrpc='2.0',id=packet['id'])
        method=packet.get('method')
        if method=='initialize':
            response['result']=dict(protocolVersion=packet['params']['protocolVersion'],
                capabilities={'tools':{}},serverInfo=dict(name='avenox',version='1'))
        elif method=='tools/list' and ready:response['result']=dict(tools=TOOLS)
        elif method=='tools/call' and ready:
            try:
                text=call(packet['params'])
                failed=False
            except Donuk:
                text=kes.DONDURMA_METNI
                failed=True
            except Sebep as e:
                text=str(e)
                failed=True
            except Exception:
                text='Hafıza işlemi doğrulanamadı. Başarılı sayma, kullanıcıya bildir.'
                failed=True
            response['result']=dict(isError=failed,content=[dict(type='text',text=text)])
        elif method=='ping':response['result']={}
        else:response['error']=dict(code=-32601,message='Unknown method')
        print(json.dumps(response),flush=True)
if __name__=='__main__':main()
