"""Yerel Avenox ve tek kullanımlık Opus istemcisi."""
import os,sys,subprocess,uuid,json
from pathlib import Path
D=Path.home()/'.local/share/avenox-sade'
sys.path.insert(0,str(D/'template/.claude/scripts'))
from beyin_v3_secrets import redact
sys.path.insert(0,str(D))
OPUS='claude-opus-5-5'
def yerel_bolge():
    try:link=os.readlink('/etc/localtime')
    except OSError:return None
    return link.rsplit('zoneinfo/',1)[1] if 'zoneinfo/' in link else None

def command(system):
    model=OPUS
    cfg=Path.home()/'.claude/settings.json'
    if cfg.resolve(strict=True)!=cfg:raise ValueError
    sid=str(uuid.uuid4())
    env=dict(HOME='/empty',USER='tester',SHELL='/bin/bash',PATH='/usr/bin:/bin',CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',DISABLE_AUTOUPDATER='1',DISABLE_TELEMETRY='1',DISABLE_ERROR_REPORTING='1',CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1')
    bolge=yerel_bolge()
    if bolge:env['TZ']=bolge
    cmd=['/usr/bin/bwrap','--unshare-user','--unshare-all','--share-net','--die-with-parent','--disable-userns','--cap-drop','ALL','--ro-bind','/usr','/usr','--symlink','usr/bin','/bin','--symlink','usr/lib','/lib','--symlink','usr/lib','/lib64','--dev','/dev','--proc','/proc','--tmpfs','/tmp','--tmpfs','/empty','--dir','/project']
    for f in ('/etc/resolv.conf','/etc/hosts','/etc/ssl/certs/ca-certificates.crt','/etc/nsswitch.conf','/etc/passwd'):cmd+=['--ro-bind',f,f]
    cmd+=['--ro-bind',cfg,'/profile/settings.json','--ro-bind',(Path.home()/'.local/bin/claude').resolve(strict=True),'/cli','--remount-ro','/','--chdir','/project','--','/cli','-p','--restricted','--settings','/profile/settings.json','--setting-sources','','--system-prompt',system,'--tools','','--strict-mcp-config','--permission-mode','dontAsk','--verbose','--model',model,'--effort','medium','--output-format','stream-json','--session-id',sid]
    cmd.append('--no-session-persistence')
    return cmd,env,sid

def engine(root, args, payload=None, timeout=25):
    vault=root/'vault'
    vault.mkdir(exist_ok=True,mode=0o700)
    cmd=[sys.executable,'-I','-B',D/'scripts/beyin_v3.py','--vault',vault,'--state',root/'state','--json',*args]
    p=subprocess.run(cmd,input=json.dumps(payload,ensure_ascii=False),text=True,capture_output=True,cwd=root,timeout=timeout,env={'PATH':'/usr/bin:/bin','HOME':str(root),'BEYIN_UPDATES_OFF':'1'})
    if p.returncode:raise RuntimeError('Avenox')
    return json.loads(p.stdout)

