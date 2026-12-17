"""Aktarım envanteri ve kovaları: eski Claude notlarını ve kasayı salt okunur tarar, sınıflar."""
import hashlib,os,re,sys
from urllib.parse import unquote
from dataclasses import dataclass,field
from datetime import datetime
from pathlib import Path
import istemci,notlar
_MOTOR=str(istemci.D/'template/.claude/scripts')
if _MOTOR not in sys.path:sys.path.insert(0,_MOTOR)
from beyin_v3 import sensitive_excluded,normalize_privacy_metadata
from beyin_v3_sync import parse

ESIK=datetime.fromisoformat('2026-12-12T12:00:00+03:00')

@dataclass(frozen=True)
class Kaynaklar:
    claude_kok:Path
    kasa:Path

@dataclass
class Kaynak:
    tur:str
    yol:Path
    goreli:str
    sha256:str
    mtime:float
    ikili:bool
    on_bilgi:dict=field(default_factory=dict)
    govde:str=''
    klasor:str|None=None
    proje:str|None=None
    sir:int=0
    eleme:list=field(default_factory=list)
    fihristte:bool=False

def _kodla(yol)->str:
    return re.sub(r'[^A-Za-z0-9-]','-',str(yol))

def klasor_yolu(ad:str,kok:Path=Path('/'))->Path|None:
    """Kodlanmış klasör adını dosya sisteminde derinlik öncelikli arar; tek eşleşme döner."""
    if not ad.startswith('-'):return None
    bulunan=[]
    def ara(dizin:Path,kalan:str):
        if len(bulunan)>1:return
        try:
            with os.scandir(dizin) as it:cocuklar=[e for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:return
        for e in cocuklar:
            k=_kodla(e.name)
            if not kalan.startswith(k):continue
            if len(kalan)==len(k):bulunan.append(Path(e.path))
            elif kalan[len(k)]=='-':ara(Path(e.path),kalan[len(k)+1:])
            if len(bulunan)>1:return
    ara(Path(kok),ad[1:])
    return bulunan[0] if len(bulunan)==1 else None

def eleme_kosullari(k:Kaynak)->list[str]:
    cikti=[]
    if k.on_bilgi and notlar.emekli_mi(k.on_bilgi.get('status')):cikti.append('emekli-status')
    if k.on_bilgi:
        ob,_,celiski=normalize_privacy_metadata(k.on_bilgi)
        if celiski or ob.get('visibility')=='private':cikti.append('gizli')
    parcalar=list(Path(k.goreli).parts[:-1])+(list(Path(k.proje).parts) if k.proje else [])
    if any(sensitive_excluded(p) for p in parcalar):cikti.append('hassas-klasor')
    return cikti

def _fihrist_baglantilari(metin:str)->set[str]:
    ad=set()
    for m in re.finditer(r'\]\(\s*<?([^)>\s]+)',metin):
        h=m[1].split('#')[0]
        if h.startswith('./'):h=h[2:]
        ad.add(h)
        ad.add(unquote(h))
    for m in re.finditer(r'\[\[([^\]|#]+)',metin):
        a=m[1].strip();ad.add(a);ad.add(a+'.md')
    return ad

def _oku(yol:Path,tur:str,goreli:str,durum_kok:Path)->Kaynak:
    bayt=yol.read_bytes()
    st=yol.stat()
    k=Kaynak(tur,yol,goreli,hashlib.sha256(bayt).hexdigest(),st.st_mtime,False)
    try:metin=bayt.decode('utf-8')
    except UnicodeDecodeError:
        k.ikili=True;return k
    govde=metin
    if yol.suffix=='.md':
        try:ob,govde=parse(metin)
        except ValueError:ob,govde={},metin
        if isinstance(ob,dict):k.on_bilgi=ob
        else:govde=metin
    k.govde=govde
    k.sir=istemci.redact(metin,durum_kok)[1]
    return k

def envanter(k:Kaynaklar,durum_kok:Path,kok:Path=Path('/'))->tuple[list[Kaynak],list[Path]]:
    sonuc,atlanan=[],[]
    fihrist_ad:dict[str,set[str]]={}
    cozum:dict[str,str|None]={}
    claude=Path(k.claude_kok)
    if claude.is_dir():
        for d in sorted(claude.iterdir()):
            m=d/'memory'
            if d.is_symlink() or m.is_symlink():
                atlanan.append(d if d.is_symlink() else m)
                continue
            if not d.is_dir() or not m.is_dir():continue
            for f in sorted(m.glob('*.md')):
                if f.is_symlink():atlanan.append(f);continue
                if not f.is_file():continue
                tur='memory-fihrist' if f.name=='MEMORY.md' else 'claude'
                n=_oku(f,tur,d.name+'/'+f.name,durum_kok)
                n.klasor=d.name
                if d.name not in cozum:
                    y=klasor_yolu(d.name,kok);cozum[d.name]=str(y) if y else None
                n.proje=cozum[d.name]
                if tur=='memory-fihrist':fihrist_ad[d.name]=_fihrist_baglantilari(n.govde)
                sonuc.append(n)
        for n in sonuc:
            if n.tur=='claude':n.fihristte=n.yol.name in fihrist_ad.get(n.klasor,())
    kasa=Path(k.kasa)
    for alt,tur in (('wiki','wiki'),('.raw','raw')):
        taban=kasa/alt
        if taban.is_symlink():atlanan.append(taban);continue
        if not taban.is_dir():continue
        for dizin,altlar,dosyalar in os.walk(taban):
            altlar.sort()
            for a in list(altlar):
                if (Path(dizin)/a).is_symlink():atlanan.append(Path(dizin)/a);altlar.remove(a)
            for ad in sorted(dosyalar):
                f=Path(dizin)/ad
                if f.is_symlink():atlanan.append(f);continue
                if not f.is_file():continue
                if tur=='wiki' and not ad.endswith('.md'):continue
                sonuc.append(_oku(f,tur,f.relative_to(kasa).as_posix(),durum_kok))
    for n in sonuc:n.eleme=eleme_kosullari(n)
    return sonuc,atlanan

_ATIF=re.compile(r'\.claude/projects/([^/\s"\'`<>()\[\]]+)/memory/([^/\s"\'`<>()\[\]|,;]+?\.md)')

_AD=r'[^/\s"\'`<>()\[\]|,;]'
_ATIF=re.compile(r'\.claude/projects/([^/\s"\'`<>()\[\]]+)/memory/('+_AD+r'+?\.md)')
_CIPLAK=re.compile(r'`([^`/\s]+\.md)`')

def _ad_haritasi(claude_kok:Path)->dict[str,str|None]:
    h:dict[str,str|None]={}
    for f in sorted(Path(claude_kok).glob('*/memory/*.md')):
        if f.is_symlink() or f.parent.parent.is_symlink() or f.parent.is_symlink():continue
        h[f.name]=None if f.name in h else f.parent.parent.name+'/'+f.name
    return h

def kasa_atiflari(kasa:Path,claude_kok:Path|None=None)->dict[str,set[str]]:
    """Anahtar `<klasör>/<dosya>`, değer atfın geçtiği `wiki/...` ve `.raw/...` yolları.
    Tam yola ek olarak, `claude_kok` verilirse tek bir Claude notuna ait backtick içinde ad.md atfı da sayılır."""
    kasa=Path(kasa);atif:dict[str,set[str]]={}
    adlar=_ad_haritasi(claude_kok) if claude_kok else {}
    for alt in ('.raw/sources','wiki'):
        taban=kasa/alt
        if taban.is_symlink() or not taban.is_dir():continue
        for dizin,altlar,dosyalar in os.walk(taban):
            altlar[:]=[a for a in altlar if not (Path(dizin)/a).is_symlink()]
            for ad in dosyalar:
                f=Path(dizin)/ad
                if f.is_symlink() or not f.is_file():continue
                if alt=='wiki' and not ad.endswith('.md'):continue
                try:metin=f.read_text(encoding='utf-8')
                except (UnicodeDecodeError,OSError):continue
                yol=f.relative_to(kasa).as_posix()
                for m in _ATIF.finditer(metin):
                    atif.setdefault(unquote(m[1])+'/'+unquote(m[2]),set()).add(yol)
                for m in _CIPLAK.finditer(metin):
                    anahtar=adlar.get(m[1])
                    if anahtar:atif.setdefault(anahtar,set()).add(yol)
    return atif

def kasa_kapsami(sayfa:Kaynak,atiflar:dict,kok:Path=Path('/'))->tuple[str,str|None]:
    if not sayfa.goreli.startswith('wiki/entities/'):return 'genel',None
    klasorler={a.split('/',1)[0] for a,s in atiflar.items() if sayfa.goreli in s}
    if len(klasorler)==1:
        y=klasor_yolu(next(iter(klasorler)),kok)
        if y:return 'proje',str(y)
    return 'genel',None

def kovalar(kaynaklar,esik:datetime,atiflar:dict)->dict[str,list[Kaynak]]:
    k={'a':[],'b':[],'c':[]}
    t=esik.timestamp()
    for n in kaynaklar:
        if n.tur!='claude':continue
        if n.mtime>t:k['a'].append(n)
        elif n.goreli not in atiflar:k['b'].append(n)
        else:k['c'].append(n)
    return k

def en_yakin(dizinli_kok:Path,k:Kaynak,n:int=3)->list[str]:
    ob=k.on_bilgi or {}
    baslik=str(ob.get('title') or ob.get('name') or Path(k.goreli).stem)
    sorgu=' '.join((baslik+' '+str(ob.get('description') or '')).split())[:500]
    if not sorgu:return []
    out=istemci.engine(Path(dizinli_kok),['context','--list','--strip-fillers','--limit',str(n),'--',sorgu],timeout=120)
    yollar=[]
    for r in out.get('records',[]):
        s=r.get('source')
        if isinstance(s,str) and s.startswith('wiki/') and s not in yollar:yollar.append(s)
    return yollar[:n]

def sha_envanteri(kaynaklar)->dict[str,str]:
    return {n.goreli:n.sha256 for n in kaynaklar}
