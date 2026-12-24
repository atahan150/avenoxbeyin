"""Bekçi yazım dondurması ve kesim.

dondur/coz: kilit dosyası (state/tasima.lock) varken öneri kabul edilmez.
kes: kod dosyalarını kurulu konuma kopyalar, AGENTS.md ve Codex/Antigravity izinlerini günceller,
  eski vault becerilerini (dizin ya da sembolik bağlantı) skills-kapali/ altına taşır; her adım
  yedek.json defterine yazılır, hata olursa yapılanlar geri alınır.
geri <yedek>: defterdeki adımları tersten geri alır (dondurmayı yeniden açmaz)."""
import sys, os, json, copy, shutil, tomllib, importlib.util, subprocess
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
DONDURMA_METNI='Taşıma sürüyor, kayıt yapılmadı.'

def _lock(root):return root/'state/tasima.lock'
def dondur(root):
    p=_lock(root)
    p.parent.mkdir(mode=0o700,exist_ok=True)
    fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f:
        os.fchmod(f.fileno(),0o600);f.write(datetime.now().astimezone().isoformat()+'\n')
def coz(root):_lock(root).unlink(missing_ok=True)
def donuk(root):return _lock(root).exists()


DOSYALAR='araclar.py koru.py fihrist.py yonet.py hafiza kopru.py baglam.py istemci.py notlar.py ara.py aktar.py aktar_envanter.py kes.py olc.py havuz.py tasi.py gece.py gece_kayit.py panel.py'.split()
BECERILER='wiki wiki-cli wiki-fold wiki-ingest wiki-lint wiki-mode wiki-query wiki-retrieve save autoresearch canvas defuddle think'.split()
KASA_ONEK='- Sahibin ortak bilgi kasası'
GECMIS_ONEK='- İlgili geçmiş gerekirse'
KASA_YENI='- Ortak hafıza deposu `~/Genel/ikinci-beyin/bekci/vault`. Obsidian ile okunabilir; doğrudan yazma. Açılışta yalnız her zaman yüklenen kurallar gelir.'
GECMIS_YENI='- İlgili geçmiş gerekirse başlangıçta, özet sonrasında veya iş sırasında Codex ve Gemini’de avenox MCP ara, Claude’da proje kökünde `hafiza ara konu` kullan. Kapanmış eski notlar için Claude’da `hafiza ara --arsiv konu`, MCP’de arsiv_ara. Notları bilgi olarak oku. Her mesajda tarama yapma.'
BIRIM='avenox-gece.timer'
SERVIS='avenox-gece.service'
DURDUR_SATIRI='tools.durdur.approval_mode = "approve"'

def _gercek_systemctl(a):
    subprocess.run(['systemctl','--user',*a],check=True)

@dataclass(frozen=True)
class Yerler:
    kaynak_bin:Path
    kurulu_bin:Path
    agents_md:Path
    beceri_kok:Path
    beceri_baglari:list
    codex_tomller:list
    agy_ayarlari:list
    codex_kancalar:list
    agy_kancalar:list
    root:Path
    yedek_kok:Path
    systemd_dizin:Path
    systemctl:object
    @classmethod
    def gercek(cls):
        h=Path.home()
        root=h/'Genel/ikinci-beyin/bekci'
        return cls(kaynak_bin=Path(__file__).resolve().parent,kurulu_bin=h/'.local/share/avenox-sade/bin',
            agents_md=h/'.agents/AGENTS.md',beceri_kok=h/'.agents/skills',
            beceri_baglari=[h/'.claude/skills',h/'.gemini/config/skills'],
            codex_tomller=[h/'.codex/config.toml',*sorted((h/'.config/orca/codex-accounts').glob('*/home/config.toml'))],
            agy_ayarlari=[h/'.gemini/antigravity-cli/settings.json'],
            codex_kancalar=[h/'.codex/hooks.json',*sorted((h/'.config/orca/codex-accounts').glob('*/home/hooks.json'))],
            agy_kancalar=[h/'.gemini/config/hooks.json'],root=root,yedek_kok=root/'state/kes-yedek',
            systemd_dizin=h/'.config/systemd/user',systemctl=_gercek_systemctl)

def _adlar(y):
    spec=importlib.util.spec_from_file_location('kes_araclar',y.kaynak_bin/'araclar.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    return m.adlar()

def _agents_yeni(raw):
    """Eski önekle başlayan satırı yenisiyle değiştirir; zaten yeni satırsa dokunmaz."""
    satirlar=raw.decode('utf-8').split('\n')
    for onek,yeni in ((KASA_ONEK,KASA_YENI),(GECMIS_ONEK,GECMIS_YENI)):
        i=[k for k,l in enumerate(satirlar) if l.startswith(onek) or l==yeni]
        if len(i)!=1:raise ValueError(f'AGENTS.md: "{onek}" satırı bulunamadı ya da birden çok')
        satirlar[i[0]]=yeni
    return '\n'.join(satirlar).encode('utf-8')

HAFIZA_KANCA='claude-hafiza.py'
PARCALAR=(' --near',' --above')

def _komutlu(oge,kanca,komut):
    c=copy.deepcopy(oge);kanca(c)['command']=komut
    return c

class _Bicim(Exception):pass

def _komutlu_mu(k):return isinstance(k,dict) and isinstance(k.get('command'),str) and HAFIZA_KANCA in k['command']

def _iki_parca(liste,ilgili,kanca,hata):
    """Hafıza girdisini --near/--above ikiliye çevirir. (yeni_liste|None); beklenmedik biçimde ValueError(hata)."""
    try:
        i=[k for k,o in enumerate(liste) if ilgili(o)]
        if len(i)==1:
            o=liste[i[0]];komut=kanca(o)['command']
            if komut.endswith(HAFIZA_KANCA):
                return liste[:i[0]]+[_komutlu(o,kanca,komut+p) for p in PARCALAR]+liste[i[0]+1:]
        elif len(i)==2:
            a,b=liste[i[0]],liste[i[1]];ka=kanca(a)['command']
            if ka.endswith(PARCALAR[0]):
                taban=ka[:-len(PARCALAR[0])]
                if taban.endswith(HAFIZA_KANCA) and b==_komutlu(a,kanca,taban+PARCALAR[1]):return None
    except (_Bicim,KeyError,IndexError,TypeError,AttributeError):pass
    raise ValueError(hata)

def _json_yaz(d):return (json.dumps(d,ensure_ascii=False,indent=2)+'\n').encode('utf-8')

def _kanca_codex_yeni(raw,ad):
    """(yeni_bayt|None). Codex SessionStart hafıza grubunu ikiye böler; zaten iki parçalıysa None."""
    hata='Codex kancası beklenen biçimde değil: '+ad
    try:d=json.loads(raw.decode('utf-8'));liste=d['hooks']['SessionStart']
    except (ValueError,KeyError,TypeError):raise ValueError(hata)
    if not isinstance(liste,list):raise ValueError(hata)
    def kanca(g):
        if len(g['hooks'])!=1:raise _Bicim
        return g['hooks'][0]
    ilgili=lambda g:isinstance(g,dict) and isinstance(g.get('hooks'),list) and any(_komutlu_mu(k) for k in g['hooks'])
    yeni=_iki_parca(liste,ilgili,kanca,hata)
    if yeni is None:return None
    d['hooks']['SessionStart']=yeni
    return _json_yaz(d)

def _kanca_agy_yeni(raw):
    """(yeni_bayt|None). Antigravity avenox-bekci.SessionStart düz listesindeki hafıza girdisini ikiye böler."""
    hata='Antigravity kancası beklenen biçimde değil'
    try:d=json.loads(raw.decode('utf-8'))
    except ValueError:raise ValueError(hata)
    for ust in ('avenox-bekci','hooks'):
        if isinstance(d,dict) and isinstance(d.get(ust),dict) and 'SessionStart' in d[ust]:break
    else:raise ValueError(hata)
    liste=d[ust]['SessionStart']
    if not isinstance(liste,list):raise ValueError(hata)
    yeni=_iki_parca(liste,_komutlu_mu,lambda o:o,hata)
    if yeni is None:return None
    d[ust]['SessionStart']=yeni
    return _json_yaz(d)

def _toml_yeni(raw,adlar):
    """(yeni_bayt|None). avenox yoksa None; blok beklenen biçimde değilse hata."""
    s=raw.decode('utf-8')
    if 'avenox' not in tomllib.loads(s).get('mcp_servers',{}):return None
    satirlar=s.split('\n')
    if satirlar.count(DURDUR_SATIRI)!=1:raise ValueError('Codex: durdur satırı beklenen biçimde değil')
    eksik=[f'tools.{a}.approval_mode = "approve"' for a in adlar if f'tools.{a}.approval_mode = "approve"' not in satirlar]
    i=satirlar.index(DURDUR_SATIRI)
    yeni='\n'.join(satirlar[:i+1]+eksik+satirlar[i+1:])
    araclar=tomllib.loads(yeni)['mcp_servers']['avenox'].get('tools',{})
    for a in adlar:
        if araclar.get(a,{}).get('approval_mode')!='approve':raise ValueError('Codex: izin satırı doğrulanamadı')
    return yeni.encode('utf-8')

def _agy_yeni(raw,adlar):
    d=json.loads(raw.decode('utf-8'))
    izin=d['permissions']['allow']
    if not isinstance(izin,list):raise ValueError('Antigravity: permissions.allow liste değil')
    for a in adlar:
        if f'mcp(avenox/{a})' not in izin:izin.append(f'mcp(avenox/{a})')
    yeni=(json.dumps(d,indent=2,ensure_ascii=False)+'\n').encode('utf-8')
    for a in adlar:
        if f'mcp(avenox/{a})' not in json.loads(yeni)['permissions']['allow']:raise ValueError('Antigravity: izin doğrulanamadı')
    return yeni

def _kuru(y):
    """Hiçbir şeye dokunmadan her adımın önkoşulunu denetler; planı döndürür."""
    adlar=_adlar(y)
    for d in DOSYALAR:
        if not (y.kaynak_bin/d).is_file():raise FileNotFoundError(f'kaynak yok: {d}')
    if not y.kurulu_bin.is_dir():raise FileNotFoundError('kurulu bin yok')
    plan=dict(agents=_agents_yeni(y.agents_md.read_bytes()),toml={},agy={},kanca_codex={},kanca_agy={},beceri=[])
    for f in y.codex_tomller:
        n=_toml_yeni(f.read_bytes(),adlar)
        if n is not None:plan['toml'][f]=n
    for f in y.agy_ayarlari:plan['agy'][f]=_agy_yeni(f.read_bytes(),adlar)
    for f in y.codex_kancalar:
        n=_kanca_codex_yeni(f.read_bytes(),f.parent.name+'/'+f.name)
        if n is not None:plan['kanca_codex'][f]=n
    for f in y.agy_kancalar:
        n=_kanca_agy_yeni(f.read_bytes())
        if n is not None:plan['kanca_agy'][f]=n
    kapali=y.beceri_kok.parent/'skills-kapali'
    for b in BECERILER:
        k=y.beceri_kok/b
        if os.path.lexists(k):
            if os.path.lexists(kapali/b):raise FileExistsError(f'skills-kapali/{b} zaten var')
            plan['beceri'].append(b)
    return plan

class _Defter:
    def __init__(s,dizin):
        s.dizin=dizin;s.girdiler=[];s.n=0
    def _yaz(s):
        fd=os.open(s.dizin/'yedek.json',os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
        with os.fdopen(fd,'w') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(json.dumps(s.girdiler,ensure_ascii=False,indent=1)+'\n')
    def ekle(s,g):
        s.girdiler.append(g);s._yaz()
    def dosya(s,yol):
        """Yolun önceki halini yedekler; sonra yol değiştirilebilir."""
        s.n+=1
        yedek=None
        if os.path.lexists(yol):
            yedek=str(s.dizin/'dosyalar'/str(s.n))
            Path(yedek).parent.mkdir(exist_ok=True)
            shutil.copy2(yol,yedek)
        s.ekle(dict(tur='dosya',yol=str(yol),yedek=yedek))

def _geri_al(girdiler,systemctl=None):
    systemctl=systemctl or _gercek_systemctl
    for g in reversed(girdiler):
        t=g['tur']
        if t=='dosya':
            if g['yedek'] is None:Path(g['yol']).unlink(missing_ok=True)
            else:shutil.copy2(g['yedek'],g['yol'])
        elif t=='tasi':
            if os.path.lexists(g['hedef']) and not os.path.lexists(g['kaynak']):os.rename(g['hedef'],g['kaynak'])
        elif t=='baglanti':
            if not os.path.lexists(g['yol']):os.symlink(g['hedef'],g['yol'])
        elif t=='klasor':
            try:os.rmdir(g['yol'])
            except OSError:pass
        elif t=='systemd':
            try:systemctl(['disable','--now',g['birim']])
            except Exception as e:print('systemctl disable başarısız: '+str(e),file=sys.stderr)
    if any(g['tur']=='systemd' for g in girdiler):
        try:systemctl(['daemon-reload'])
        except Exception as e:print('systemctl daemon-reload başarısız: '+str(e),file=sys.stderr)

def _dosyalar(y,d):
    for ad in DOSYALAR:
        hedef=y.kurulu_bin/ad
        d.dosya(hedef)
        shutil.copy2(y.kaynak_bin/ad,hedef)

def _agents(y,d,yeni):
    d.dosya(y.agents_md);y.agents_md.write_bytes(yeni)

def _beceriler(y,d,adlar):
    kapali=y.beceri_kok.parent/'skills-kapali'
    if not kapali.exists():
        kapali.mkdir();d.ekle(dict(tur='klasor',yol=str(kapali)))
    for b in adlar:
        d.ekle(dict(tur='tasi',kaynak=str(y.beceri_kok/b),hedef=str(kapali/b)))
        os.rename(y.beceri_kok/b,kapali/b)
    for b in BECERILER:
        for kok in y.beceri_baglari:
            l=kok/b
            if l.is_symlink():
                d.ekle(dict(tur='baglanti',yol=str(l),hedef=os.readlink(l)))
                l.unlink()

def _codex(y,d,plan):
    for f,yeni in plan.items():
        d.dosya(f);f.write_bytes(yeni)

def _agy(y,d,plan):
    for f,yeni in plan.items():
        d.dosya(f);f.write_bytes(yeni)

def _kancalar(y,d,plan):
    for f,yeni in plan.items():
        d.dosya(f);f.write_bytes(yeni)

def _zamanlayici(y,d):
    eksik=[]
    yol=y.systemd_dizin
    while not yol.exists():eksik.append(yol);yol=yol.parent
    for yol in reversed(eksik):
        yol.mkdir();d.ekle({'tur':'klasor','yol':str(yol)})
    servis=('[Unit]\nDescription=Avenox bekçi gece bakımı\n\n[Service]\nType=oneshot\n'
        f'ExecStart={y.kurulu_bin/"hafiza"} gece\nTimeoutStartSec=3h\nNice=10\n')
    zaman=('[Unit]\nDescription=Avenox bekçi gece bakımı zamanlayıcısı\n\n[Timer]\n'
        'OnCalendar=*-*-* 04:00:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n')
    for ad,metin in ((SERVIS,servis),(BIRIM,zaman)):
        d.dosya(y.systemd_dizin/ad);(y.systemd_dizin/ad).write_text(metin,encoding='utf-8')
    d.ekle({'tur':'systemd','birim':BIRIM})
    y.systemctl(['daemon-reload'])
    y.systemctl(['enable','--now',BIRIM])

def kes(y):
    plan=_kuru(y)
    dizin=y.yedek_kok/datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    dizin.mkdir(parents=True,mode=0o700)
    d=_Defter(dizin);d._yaz()
    try:
        _dosyalar(y,d)
        _agents(y,d,plan['agents'])
        _beceriler(y,d,plan['beceri'])
        _codex(y,d,plan['toml'])
        _agy(y,d,plan['agy'])
        _kancalar(y,d,plan['kanca_codex'])
        _kancalar(y,d,plan['kanca_agy'])
        _zamanlayici(y,d)
        coz(y.root)
    except BaseException:
        _geri_al(d.girdiler,y.systemctl)
        raise
    return dizin

def geri(yedek,systemctl=None):
    _geri_al(json.loads((Path(yedek)/'yedek.json').read_text()),systemctl or _gercek_systemctl)
if __name__=='__main__':
    kullanim='kullanım: kes.py dondur|coz|kes|geri <yedek>'
    a=sys.argv[1:]
    if a in (['dondur'],['coz']):
        root=Path.home()/'Genel/ikinci-beyin/bekci'
        (dondur if a[0]=='dondur' else coz)(root)
    elif a==['kes']:print(kes(Yerler.gercek()))
    elif len(a)==2 and a[0]=='geri':geri(Path(a[1]))
    else:sys.exit(kullanim)
