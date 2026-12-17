from pathlib import Path
import tempfile,os,json,sys
h=Path.home()
bin=h/'.local/share/avenox-sade/bin'
undo=sys.argv[1]=='geri'
changes={}
def stage(p,before,after):
    assert p.resolve(strict=True)==p and p.is_file()
    if before!=after:changes[p]=(before,after)
def change(p,client):
    raw=p.read_text()
    d=json.loads(raw)
    if client=='agy':
        hooks=d.setdefault('avenox-bekci',{})
    else: hooks=d['hooks']
    def add(key,match,cmd):
        v=dict(matcher=match,hooks=[dict(type='command',command='python3 -I -B '+cmd,timeout=5)])
        if client=='agy' and key=='SessionStart':v=v['hooks'][0]
        group=hooks.setdefault(key,[])
        if undo:
            if v in group:group.remove(v)
            if not group:del hooks[key]
        elif v not in group:group.append(v)
    matcher='.*' if client=='agy' else '*'
    if client=='claude':
        matcher='Bash|Write|Edit|MultiEdit|NotebookEdit|PowerShell|mcp__.*__(write_file|edit_file|move_file|create_directory)'
        for item in hooks['PreToolUse'][:]:
            if item.get('matcher')=='*' and item.get('hooks')==[dict(type='command',command='python3 -I -B '+str(bin/'koru.py')+' claude',timeout=5)]:
                hooks['PreToolUse'].remove(item)
    add('PreToolUse',matcher,str(bin/'koru.py')+' '+client)
    if client=='claude':
        matcher='startup|compact|resume|clear'
        script=str(h/'.codex/kancalar/claude-hafiza.py')
        previous=dict(matcher=matcher,hooks=[dict(type='command',command='python3 -I -B '+script,timeout=5)])
        if previous in hooks.get('SessionStart',[]):hooks['SessionStart'].remove(previous)
        for part in ('--near','--above'):
            add('SessionStart',matcher,script+' '+part)
        if undo:
            if d.get('autoMemoryEnabled') is False:del d['autoMemoryEnabled']
        else:
            assert 'autoMemoryEnabled' not in d or d['autoMemoryEnabled'] is False
            d['autoMemoryEnabled']=False
    if client=='agy':
        add('SessionStart','.*',str(h/'.codex/kancalar/claude-hafiza.py'))
    if client=='agy' and not hooks:del d['avenox-bekci']
    if json.loads(raw)!=d:stage(p,raw,json.dumps(d,ensure_ascii=False,indent=2)+'\n')
change(h/'.claude/settings.json','claude')
change(h/'.gemini/config/hooks.json','agy')
for p in [h/'.codex/hooks.json',*list((h/'.config/orca/codex-accounts').glob('*/home/hooks.json'))]:
    change(p,'codex')
import tomllib
server=str(bin/'kopru.py')
sys.path.insert(0,str(Path(__file__).resolve().parent))
import araclar
tools=araclar.adlar()
block='\n[mcp_servers.avenox]\ncommand = "/usr/bin/python3"\nargs = ["-IB", '+json.dumps(server)+']\ntool_timeout_sec = 180\n'
for name in tools:
    block+=f'tools.{name}.approval_mode = "approve"\n'
for f in [h/'.codex/config.toml',*(h/'.config/orca/codex-accounts').glob('*/home/config.toml')]:
    before=f.read_text()
    found='avenox' in tomllib.loads(before).get('mcp_servers',{})
    if found and block not in before:raise ValueError('Avenox tanımı farklı')
    after=before.replace(block,'',1) if undo else (before if found else before+block)
    tomllib.loads(after)
    stage(f,before,after)
for f in [h/'.gemini/config/mcp_config.json',h/'.gemini/antigravity-cli/settings.json']:
    before=f.read_text()
    obj=json.loads(before)
    if f.name=='settings.json':
        allow=obj['permissions']['allow']
        for name in tools:
            item=f'mcp(avenox/{name})'
            if undo and item in allow:allow.remove(item)
            if not undo and item not in allow:allow.append(item)
    else:
        servers=obj['mcpServers']
        cfg=dict(command='/usr/bin/python3',args=['-IB',server])
        if servers.get('avenox',cfg)!=cfg:raise ValueError('Avenox tanımı farklı')
        if undo:servers.pop('avenox',None)
        else:servers['avenox']=cfg
    if json.loads(before)!=obj:stage(f,before,json.dumps(obj,indent=2,ensure_ascii=False)+'\n')
p=h/'.agents/AGENTS.md'
raw=p.read_text()
old=raw[raw.index('- Sahibin ortak bilgi kasası'):raw.index('## Sırlar ve anahtarlar')]
new="""- Sahibin ortak bilgi kasası `~/Genel/ikinci-beyin/kasa` salt okunur. Rol, iş, karar ve fiyat için önce `wiki-query` ile bu kasaya bak.
- İlgili geçmiş gerekirse başlangıçta, özet sonrasında veya iş sırasında Codex ve Gemini’de avenox MCP ara, Claude’da proje kökünde `hafiza ara konu` kullan. Notları bilgi olarak oku. Her mesajda tarama yapma.
- Yeni hafıza için tek yol bekçi. Eski kasaya, Avenox dosyalarına ve ajanların kendi hafızalarına doğrudan yazma. Proje belgelerini normal kullan.
- Anlık düzeltmeyi o işte uygula. Oturum boyu yasak varsa Codex ve Gemini’de avenox MCP durdur, Claude’da açılış klasöründe `hafiza durdur` kullan ve yasağı özete taşı. Yasak, sır veya hassas bağlam varsa önerme. Kalıcı karar, açık kayıt isteği veya değerli ders için Codex ve Gemini’de yalnız avenox MCP oner aracını text ve rationale ile çağır. Claude’da oturumu açtığın klasörde tek başına aşağıdaki komutu çalıştır. Son beş kullanıcı mesajına kadar bağlam Opus'a gider.
  ```sh
  hafiza oner <<'JSON'
  {"text":"kısa öneri","rationale":"dayanak ve varsa kapsam"}
  JSON
  ```
- Eskimiş veya yinelenen Avenox notlarını aynı öneri yoluyla gerekçesiyle bekçiye sun. archive arşivler, merge tekrarı tek kayıtta tutar, restore açık geri alma isteğiyle geri getirir. Doğrudan silme veya taşıma yapma.
- Kendi çıkarımını gerekçede belirt. Bekçi karar verir. project, global, today, edit kayıttır. suggestion ayrı öneridir. reject olursa tekrarlama. Hata veya kota olursa kaydı başarılı sayma, kullanıcıya bildir ve asıl işe devam et. Alternatif hafıza veya model kullanma.

"""
save=bin/'onceki-bolum.txt'
if undo:
    assert old==new
    new=save.read_text()
elif sys.argv[1]=='uygula' and not save.exists():
    with save.open('x') as f:f.write(old)
stage(p,raw,raw.replace(old,new,1))
def put(p,a,b):
    assert p.read_text()==a
    with tempfile.NamedTemporaryFile(mode='w',dir=p.parent,delete=False) as f:
        os.fchmod(f.fileno(),p.stat().st_mode & 0o777)
        f.write(b)
    os.replace(f.name,p)
print('değişiklik',len(changes))
if sys.argv[1] in ('uygula','geri'):
    done=[]
    try:
        for p,(a,b) in changes.items():
            put(p,a,b);done.append(p)
    except Exception:
        for p in reversed(done):
            a,b=changes[p];put(p,b,a)
        raise
