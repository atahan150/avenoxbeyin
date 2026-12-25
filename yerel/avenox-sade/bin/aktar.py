"""Tek seferlik hafıza aktarımı. Alt komutlar: kuru (rapor ve plan üretir, hiçbir şey taşımaz), uygula, geri;
bagla (bir claude klasörünün kapsamı genel olan notlarını bir projeye bağlar, --uygula ile yazar), bagla-geri."""
import fcntl,hashlib,json,os,re,subprocess,sys,tempfile,time
from contextlib import ExitStack,contextmanager
from datetime import datetime
from pathlib import Path
import aktar_envanter as ae,istemci,kes,notlar,tasi
from aktar_envanter import Kaynaklar

HEDEF_ALTLAR=('notes','wiki','arsiv','knowledge')

class HedefDoluHatasi(Exception):
    def __init__(self,liste):
        self.liste=liste
        super().__init__('Hedef boş değil: '+', '.join(str(p) for p in liste))

class DondurmaYokHatasi(Exception):pass
class RaporVarHatasi(Exception):pass
class KilitHatasi(Exception):pass
class ManifestVarHatasi(Exception):pass
class SyncHatasi(Exception):pass
class BaglaHatasi(Exception):pass
class KaynakDegistiHatasi(Exception):
    def __init__(self,liste):
        self.liste=liste
        super().__init__('Kaynak kuru çalıştırmadan sonra değişti: '+', '.join(liste))

def _hedef_dolu(hedef:Path)->list[Path]:
    bulunan=[]
    for alt in HEDEF_ALTLAR:
        taban=hedef/'vault'/alt
        if taban.is_dir():bulunan+=sorted(taban.rglob('*.md'))
    return bulunan

def _yaz(yol:Path,veri):
    """str ya da bytes yazar (yeni dosya, O_EXCL). Yarım kalan dosya (bu çağrının yarattığı) silinir; fsync yapılır."""
    bayrak=os.O_WRONLY|os.O_CREAT|os.O_EXCL
    fd=os.open(yol,bayrak,0o600)
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(veri if isinstance(veri,bytes) else veri.encode('utf-8'))
            f.flush();os.fsync(f.fileno())
    except BaseException:
        try:os.unlink(yol)
        except OSError:pass
        raise

def _yerinde_yaz(yol:Path,veri:str):
    """Var olan dosyayı atomik değiştirir: aynı klasörde 0600 geçici dosya, fsync, os.replace."""
    yol=Path(yol)
    fd,gecici=tempfile.mkstemp(dir=yol.parent,prefix='.'+yol.name+'.',suffix='.tmp')
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(veri.encode('utf-8'))
            f.flush();os.fsync(f.fileno())
        os.replace(gecici,yol)
    except BaseException:
        try:os.unlink(gecici)
        except OSError:pass
        raise
    dfd=os.open(yol.parent,os.O_RDONLY)
    try:os.fsync(dfd)
    finally:os.close(dfd)

def _satir(s):return ' '.join(str(s).split())

def _kisalt(s:str,sinir:int=120)->str:
    """Boşlukları tekleştirir; sınırı aşarsa kelime sınırında keser, sonuna `…` koyar (toplam <= sinir)."""
    s=_satir(s)
    if len(s)<=sinir:return s
    bas=s[:sinir-1]
    if s[sinir-1]!=' ' and ' ' in bas:bas=bas[:bas.rfind(' ')]
    return bas.rstrip()+'…'

def _baslik(n:ae.Kaynak)->str:
    if n.fihrist and _satir(n.fihrist[0]):return _satir(n.fihrist[0])
    ob=n.on_bilgi or {}
    return next((_satir(v) for v in (ob.get('name'),ob.get('title')) if v and _satir(v)),Path(n.goreli).stem)

def _ozet(n:ae.Kaynak)->str:
    if n.fihrist and _satir(n.fihrist[1]):return _kisalt(n.fihrist[1])
    ob=n.on_bilgi or {}
    if _satir(ob.get('description') or ''):return _kisalt(ob['description'])
    for par in re.split(r'\n\s*\n',(n.govde or '').strip()):
        if par.strip():return _kisalt(par)
    return ''

def kuru(k:Kaynaklar,hedef_kok:Path,rapor_dizini:Path,parti:str,*,kok:Path=Path('/'))->Path:
    hedef_kok=Path(hedef_kok);rapor_dizini=Path(rapor_dizini)
    dolu=_hedef_dolu(hedef_kok)
    if dolu:raise HedefDoluHatasi(dolu)
    if not kes.donuk(hedef_kok):raise DondurmaYokHatasi('Yazma dondurulmadan kuru çalıştırma yapılmaz.')
    plan_yolu=hedef_kok/'state'/('aktarim-%s-plan.json'%parti)
    rapor_yolu=rapor_dizini/('aktarim-raporu-%s.md'%parti)
    if plan_yolu.exists() or rapor_yolu.exists():raise RaporVarHatasi('Bu parti için plan ya da rapor var: '+parti)
    durum=hedef_kok/'state'
    t0=time.monotonic()
    kaynaklar,atlanan=ae.envanter(k,durum,kok)
    claude_notlari=[n for n in kaynaklar if n.tur in ('claude','memory-fihrist')]
    sayfalar=[n for n in kaynaklar if n.tur=='wiki']
    ogeler:dict[str,dict]={}
    for n in claude_notlari:
        o={'kaynak':n.tur,'klasor':n.klasor,'mtime':n.mtime,'proje_yolu':n.proje}
        if n.tur=='memory-fihrist':o.update(karar='arsiv',gerekce='memory fihristi')
        elif n.eleme:o.update(karar='arsiv',gerekce='eleme: '+', '.join(n.eleme))
        else:
            o.update(karar='ekle',baslik=_baslik(n),ozet=_ozet(n))
            if n.proje:o.update(yukle='her-zaman',kapsam='proje',proje=n.proje)
            else:o.update(yukle='arandiginda',kapsam='genel',proje=None)
        ogeler[n.goreli]=o
    sirlar={n.goreli:n.sir for n in kaynaklar if n.sir>0}
    eleme_takilan=[(n.goreli,n.eleme) for n in claude_notlari if n.tur=='claude' and n.eleme]
    eleme_takilan+=[(p.goreli,['hassas-klasor']) for p in sayfalar if 'hassas-klasor' in p.eleme]
    emekli_gizli=[]
    for p in sayfalar:
        if 'gizli' in p.eleme or 'emekli-status' in p.eleme:
            emekli_gizli.append((p.goreli,'gizli' if 'gizli' in p.eleme else str(notlar.durum_degeri(p.on_bilgi))))
    sure=time.monotonic()-t0
    arsiv={}
    for o in ogeler.values():
        if o['karar']=='arsiv':arsiv[o['klasor']]=arsiv.get(o['klasor'],0)+1
    eklenen={a:o for a,o in ogeler.items() if o['karar']=='ekle'}
    yuklenecek:dict[str,int]={}
    for o in eklenen.values():
        if o['yukle']=='her-zaman':yuklenecek[o['proje']]=yuklenecek.get(o['proje'],0)+1
    bulunamayan=sorted(a for a,o in eklenen.items() if o['yukle']=='arandiginda')
    ikili=[n.goreli for n in kaynaklar if n.tur=='raw' and n.ikili]
    plan={'parti':parti,'olusturma':datetime.now().astimezone().isoformat(),'sha_envanteri':ae.sha_envanteri(kaynaklar),
          'ogeler':ogeler,'sirlar':sirlar,'eleme_takilan':dict(eleme_takilan),
          'emekli_gizli':dict(emekli_gizli),'ikili':ikili,'atlanan':[str(p) for p in atlanan],'arsiv_sayilari':arsiv}
    s=[]
    s+=['# Aktarım raporu '+parti,'','## Sayılar','']
    s+=['- Claude notu: %d'%sum(1 for n in kaynaklar if n.tur=='claude'),
        '- Her-zaman (oturum başında yüklenecek): %d'%sum(yuklenecek.values()),
        '- Arandiginda (aranınca bulunur): %d'%len(bulunamayan),
        '- Kasa wiki sayfası: %d'%len(sayfalar),'- Ham dosya: %d (ikili: %d)'%(sum(1 for n in kaynaklar if n.tur=='raw'),len(ikili)),
        '- Süre: %.1f sn'%sure,'']
    def bolum(ad,satirlar,not_=None):
        s.extend(['## '+ad,''])
        if not_:s.extend([not_,''])
        s.extend(satirlar or ['(yok)']);s.append('')
    bolum('Emekli/gizli işaretli kasa sayfaları',['- [ ] %s · %s · etkin yap'%(g,d) for g,d in emekli_gizli],
          '[x] = etkin; işaretsiz = arşiv. Gizli işaretli sayfada [x] yalnız `durum: etkin` yazar, gizlilik işaretini kaldırmaz (motor aramaya yine almaz).')
    bolum('Motor eleme koşuluna takılanlar',['- %s · %s'%(g,', '.join(e)) for g,e in eleme_takilan],'Claude notları yalnız arşive alınır; kasa sayfaları (hassas klasör) aktarılır.')
    bolum('Oturum başında yüklenecek Claude notları (klasör bazında sayı)',['- %s · %d'%(p,c) for p,c in sorted(yuklenecek.items())])
    bolum('Klasörü bulunamayan Claude notları (aranınca bulunur)',['- '+a for a in bulunamayan])
    bolum('İkili ham dosyalar (süzülmedi)',['- '+g for g in ikili])
    bolum('Arşiv (klasör bazında sayı)',['- %s · %d'%(d,c) for d,c in sorted(arsiv.items())])
    bolum('İçinde sır benzeri ifade geçen dosyalar (maskelenmeden aktarılır)',['- %s · %d işaret'%(g,c) for g,c in sorted(sirlar.items())],
          'Yalnız bilgi; onay gerekmez, değerler rapora yazılmaz.')
    durum.mkdir(mode=0o700,exist_ok=True)
    rapor_dizini.mkdir(mode=0o700,parents=True,exist_ok=True)
    _yaz(plan_yolu,json.dumps(plan,ensure_ascii=False,indent=1))
    _yaz(rapor_yolu,'\n'.join(s))
    return rapor_yolu

# --- uygula / geri ---
@contextmanager
def _kilitler(hedef:Path):
    """Bekçiyle aynı iki kilit; biri doluysa KilitHatasi."""
    hedef=Path(hedef)
    with ExitStack() as st:
        for ad in ('write.lock','commit.lock'):
            f=st.enter_context(os.fdopen(os.open(hedef/ad,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600),'a'))
            try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise KilitHatasi(ad+' başka süreçte tutuluyor') from None
        yield

_KUTU=re.compile(r'^- \[([ xX])\] (.*)$')

def _onaylar(rapor:Path,plan:dict)->dict[str,tuple[bool,str]]:
    """Rapordaki emekli/gizli onay satırları: {kasa sayfası: (işaretli, sayfadan sonraki metin)}."""
    anahtarlar=list(plan['emekli_gizli'])
    sonuc={};acik=False
    for satir in Path(rapor).read_text(encoding='utf-8').splitlines():
        if satir.startswith('## '):acik=satir[3:].strip()=='Emekli/gizli işaretli kasa sayfaları';continue
        m=_KUTU.match(satir)
        if not acik or not m:continue
        aday=[a for a in anahtarlar if m[2].startswith(a+' · ')]
        if aday:
            a=max(aday,key=len);sonuc[a]=(m[1] in 'xX',m[2][len(a)+3:].strip())
    return sonuc

def _hedef_yol(hedef:Path,goreli:str)->Path:
    p=Path(goreli)
    if p.is_absolute() or '..' in p.parts:raise ValueError('güvensiz yol: '+goreli)
    return Path(hedef)/p

def _dizinler(vault:Path,yol:Path):
    """`yol`un vault altındaki eksik üst klasörlerini 0700 açar."""
    eksik=[]
    d=yol.parent
    while d!=vault and not d.exists():eksik.append(d);d=d.parent
    for d in reversed(eksik):
        os.mkdir(d,0o700);os.chmod(d,0o700)

def _uyari_yaz(rapor:Path,uyarilar:list[str]):
    m=Path(rapor).read_text(encoding='utf-8')
    i=m.find('\n## Uygulama uyarıları')
    if i>=0:m=m[:i]
    m=m.rstrip('\n')+'\n\n## Uygulama uyarıları\n\n'+'\n'.join(uyarilar or ['(yok)'])+'\n'
    _yerinde_yaz(rapor,m)

def _sync(hedef:Path,uyarilar:list[str])->bool:
    try:cikti=istemci.engine(Path(hedef),['sync'],timeout=600)
    except (RuntimeError,subprocess.TimeoutExpired) as e:
        uyarilar.append('- Motor sync başarısız: %s'%type(e).__name__);return False
    conflicts=cikti.get('conflicts') or []
    for c in conflicts:uyarilar.append('- sync çakışması: '+_satir(json.dumps(c,ensure_ascii=False)))
    for w in cikti.get('warnings') or []:uyarilar.append('- sync uyarısı: '+_satir(w if isinstance(w,str) else json.dumps(w,ensure_ascii=False)))
    durum=cikti.get('status')
    if durum!='succeeded':uyarilar.append('- sync durumu: %s'%_satir(durum))
    return durum=='succeeded' and not conflicts

def _taze(metin:str,alanlar:dict)->str:
    """Metni ayrıştırmadan başına yeni JSON ön bilgi bloğu koyar."""
    return notlar._json_blok({a:v for a,v in alanlar.items() if v is not None},'\n')+metin

def uygula(k:Kaynaklar,hedef_kok:Path,rapor_dizini:Path,parti:str,*,kok:Path=Path('/'),sonuc:dict|None=None)->Path:
    """`sonuc` verilirse `sync_temiz` (motor sync başarılı ve uyarısız mı) yazılır."""
    hedef_kok=Path(hedef_kok);rapor_dizini=Path(rapor_dizini)
    durum=hedef_kok/'state'
    vault=hedef_kok/'vault'
    manifest_yolu=durum/('aktarim-%s.jsonl'%parti)
    if not kes.donuk(hedef_kok):raise DondurmaYokHatasi('Yazma dondurulmadan uygulama yapılmaz.')
    with _kilitler(hedef_kok):
        dolu=_hedef_dolu(hedef_kok)
        if dolu:raise HedefDoluHatasi(dolu)
        if manifest_yolu.exists():raise ManifestVarHatasi('Bu parti için manifest var; önce geri al: '+parti)
        plan=json.loads((durum/('aktarim-%s-plan.json'%parti)).read_text(encoding='utf-8'))
        rapor_yolu=rapor_dizini/('aktarim-raporu-%s.md'%parti)
        kaynaklar,_=ae.envanter(k,durum,kok)
        yeni=ae.sha_envanteri(kaynaklar);eski=plan['sha_envanteri']
        fark=sorted(a for a in set(yeni)|set(eski) if yeni.get(a)!=eski.get(a))
        if fark:raise KaynakDegistiHatasi(fark)
        onay=_onaylar(rapor_yolu,plan)
        uyarilar:list[str]=[]
        atiflar=ae.kasa_atiflari(k.kasa,claude_kok=k.claude_kok)
        sha_kaynak={n.goreli:n.sha256 for n in kaynaklar}
        def bayt(n:ae.Kaynak)->bytes:
            b=n.yol.read_bytes()
            if hashlib.sha256(b).hexdigest()!=sha_kaynak[n.goreli]:raise KaynakDegistiHatasi([n.goreli])
            return b
        ogeler=plan['ogeler']
        isaretli=lambda a:onay.get(a,(False,''))[0]
        def wiki_metni(n:ae.Kaynak)->str:
            metin=bayt(n).decode('utf-8')
            kap,proje=ae.kasa_kapsami(n,atiflar,kok)
            al={'kapsam':kap,'proje':proje,'yukle':'arandiginda','aktarim':parti}
            if n.goreli in plan['emekli_gizli']:
                st=notlar.durum_degeri(n.on_bilgi)
                if isaretli(n.goreli):
                    al['durum']='etkin'
                    if notlar.emekli_kaydi(n.on_bilgi):al['onceki_status']=str(st);al['status']=None
                else:
                    al.update(durum='arsiv',status='arsiv',onceki_status=None if st is None else str(st))
            else:al['durum']='etkin'
            try:metin=notlar.on_bilgi_yaz(metin,al)
            except ValueError:
                uyarilar.append('- bozuk ön bilgi, yeni blok eklendi: '+n.goreli);metin=_taze(metin,al)
            return metin
        def ham(n:ae.Kaynak)->bytes:
            return bayt(n)
        def govde_al(n:ae.Kaynak)->str:
            m=bayt(n).decode('utf-8')
            try:ob,g=notlar.parse(m)
            except ValueError:return m
            return g if isinstance(ob,dict) else m
        def not_metni(o,govde,kaynak)->str:
            al={'title':o['baslik'],'kapsam':o['kapsam'],'proje':o.get('proje') if o['kapsam']=='proje' else None,'yukle':o['yukle'],
                'ozet':o['ozet'] or None,'durum':'etkin','kaynak':[kaynak],'aktarim':parti}
            return _taze(govde,al)
        def isler():
            for n in kaynaklar:
                if n.tur=='wiki':yield 'vault/'+n.goreli,(lambda n=n:wiki_metni(n)),n.goreli
            for n in kaynaklar:
                if n.tur=='raw':yield 'vault/'+n.goreli,(lambda n=n:ham(n)),n.goreli
            gov={n.goreli:n for n in kaynaklar}
            for a,o in ogeler.items():
                if o.get('kaynak')=='claude' and o.get('karar')=='ekle':
                    yield 'vault/notes/claude/%s/%s'%(o['klasor'],gov[a].yol.name),(lambda a=a,o=o:not_metni(o,govde_al(gov[a]),a)),a
            for n in kaynaklar:
                if n.tur not in ('claude','memory-fihrist'):continue
                klasor=n.klasor
                hassas='hassas-klasor' in n.eleme
                if hassas:
                    klasor=hashlib.sha256(n.klasor.encode('utf-8')).hexdigest()[:8]
                    u='- Hassas klasör adı değişti: %s -> arsiv/claude/%s/'%(n.klasor,klasor)
                    if u not in uyarilar:uyarilar.append(u)
                def arsiv_metni(n=n,hassas=hassas):
                    st=notlar.durum_degeri(n.on_bilgi)
                    al={'kapsam':'proje' if n.proje and not hassas else 'genel','proje':None if hassas else n.proje,'durum':'arsiv','status':'arsiv',
                        'onceki_status':None if st is None else str(st),'kaynak':[n.goreli],'aktarim':parti}
                    metin=bayt(n).decode('utf-8')
                    try:return notlar.on_bilgi_yaz(metin,al)
                    except ValueError:
                        uyarilar.append('- bozuk ön bilgi, yeni blok eklendi: '+n.goreli);return _taze(metin,al)
                yield 'vault/arsiv/claude/%s/%s'%(klasor,n.yol.name),arsiv_metni,n.goreli
        # 1. geçiş: bütün yollar ve son baytlar bellekte hazırlanır; hata olursa hiçbir şey yazılmaz
        hazir=[];gorulen:set[str]=set();zamanlar:list[tuple[Path,float]]=[]
        kaynak_mtime={n.goreli:n.mtime for n in kaynaklar}
        for goreli_hedef,uret,kaynak in isler():
            yol=_hedef_yol(hedef_kok,goreli_hedef)
            if yol.exists() or yol.is_symlink() or str(yol) in gorulen:raise FileExistsError(str(yol))
            gorulen.add(str(yol))
            veri=uret()
            veri=veri if isinstance(veri,bytes) else veri.encode('utf-8')
            hazir.append((goreli_hedef,yol,veri,hashlib.sha256(veri).hexdigest(),kaynak))
            if goreli_hedef.startswith(('vault/notes/claude/','vault/arsiv/claude/')):zamanlar.append((yol,kaynak_mtime[kaynak]))
        # 2. geçiş: yalnız yazar (önce manifest satırı, fsync, sonra dosya)
        durum.mkdir(mode=0o700,exist_ok=True)
        mfd=os.open(manifest_yolu,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_APPEND,0o600)
        with os.fdopen(mfd,'a',encoding='utf-8') as mf:
            for goreli_hedef,yol,veri,sha,kaynak in hazir:
                mf.write(json.dumps({'yol':goreli_hedef,'sha256':sha,'kaynak':kaynak},ensure_ascii=False)+'\n')
                mf.flush();os.fsync(mf.fileno())
                _dizinler(vault,yol)
                _yaz(yol,veri)
        n0=len(uyarilar)
        temiz=_sync(hedef_kok,uyarilar) and len(uyarilar)==n0
        for yol,mt in zamanlar:os.utime(yol,(mt,mt))  # sync sonrası: kaynak zamanı korunur (fihrist sırası)
        if sonuc is not None:sonuc['sync_temiz']=temiz
        _uyari_yaz(rapor_yolu,uyarilar)
    return manifest_yolu

def geri(hedef_kok:Path,parti:str)->list[str]:
    hedef_kok=Path(hedef_kok);durum=hedef_kok/'state';vault=hedef_kok/'vault'
    manifest=durum/('aktarim-%s.jsonl'%parti)
    with _kilitler(hedef_kok):
        satirlar=[json.loads(s) for s in manifest.read_text(encoding='utf-8').splitlines() if s.strip()]
        yollar=[(x['yol'],_hedef_yol(hedef_kok,x['yol']),x['sha256']) for x in satirlar]
        degisen=[]
        for g,y,sha in yollar:
            if not (y.exists() or y.is_symlink()):continue
            if y.is_symlink() or not y.is_file() or hashlib.sha256(y.read_bytes()).hexdigest()!=sha:degisen.append(g)
        if degisen:return degisen
        for g,y,_ in yollar:
            if y.exists() or y.is_symlink():y.unlink()
        dizinler={p for _,y,_ in yollar for p in y.parents if vault in p.parents}
        for d in sorted(dizinler,key=lambda p:-len(p.parts)):
            try:d.rmdir()
            except OSError:pass
        if not _sync(hedef_kok,[]):
            raise SyncHatasi('Dosyalar silindi ama dizin eşitlemesi (sync) başarısız; sync yeniden çalıştırılmalı: aktar.py geri '+parti)
        hedef=durum/('aktarim-%s.geri-alindi.jsonl'%parti);i=1
        while hedef.exists():i+=1;hedef=durum/('aktarim-%s.geri-alindi-%d.jsonl'%(parti,i))
        os.replace(manifest,hedef)
    return []

def _zaman():
    return time.strftime('%Y%m%d-%H%M%S')+'-%06d'%(time.time_ns()//1000%1000000)

def bagla_plan(hedef_kok:Path,klasor:str,proje:Path,*,kok:Path=Path('/'))->list[tuple]:
    """Seçilecek notlar: kimliği notes|arsiv/claude/<klasor>/ doğrudan çocuğu, kapsamı genel, projesi boş.
    Dönen: (kimlik, sha256, eski parça, yeni parça). Hiçbir şey yazmaz."""
    hedef_kok=Path(hedef_kok)
    if not klasor.startswith('-') or '/' in klasor:raise BaglaHatasi('Klasör adı `-` ile başlamalı ve `/` içermemeli.')
    proje=Path(proje)
    if not proje.is_absolute() or not proje.is_dir():raise BaglaHatasi('Proje yolu mutlak ve var olan bir klasör olmalı.')
    proje=proje.resolve(strict=True)
    if ae.klasor_yolu(klasor,kok)!=proje:raise BaglaHatasi('Klasör adı bu proje yoluna çözülmüyor; yanlış eşleme olmasın diye durdum.')
    plan,reddedilecek=[],[]
    for arsiv in (False,True):
        for n in notlar.tara(hedef_kok/'vault',arsiv=arsiv):
            if n.kapsam!='genel' or n.proje:continue
            parcalar=n.kimlik.split('/')
            if len(parcalar)!=4 or parcalar[0] not in ('notes','arsiv') or parcalar[1:3]!=['claude',klasor]:continue
            raw=n.yol.read_bytes();metin=raw.decode('utf-8')
            try:old,new=notlar.on_bilgi_farki(metin,dict(kapsam='proje',proje=str(proje)))
            except ValueError as ex:raise BaglaHatasi('Ön bilgisi değiştirilemeyen not var, hiçbir şey yazılmadı: '+n.kimlik) from ex
            tam=metin.replace(old,new,1)
            if tasi.motor_reddeder(n.kimlik) or istemci.redact(tam,hedef_kok/'state')[1]>0:reddedilecek.append(n.kimlik)
            plan.append((n.kimlik,hashlib.sha256(raw).hexdigest(),old,new))
    if reddedilecek:raise BaglaHatasi('Bağlanamayan notlar var, hiçbir şey yazılmadı: '+', '.join(reddedilecek))
    return plan

def bagla(hedef_kok:Path,klasor:str,proje:Path,yedek_dizin:Path,*,uygula:bool=False,kok:Path=Path('/'))->dict:
    hedef_kok=Path(hedef_kok)
    if kes.donuk(hedef_kok):raise BaglaHatasi(kes.DONDURMA_METNI)
    if not uygula:return dict(notlar=[p[0] for p in bagla_plan(hedef_kok,klasor,proje,kok=kok)],yedek=None)
    with _kilitler(hedef_kok):
        if kes.donuk(hedef_kok):raise BaglaHatasi(kes.DONDURMA_METNI)
        plan=bagla_plan(hedef_kok,klasor,proje,kok=kok)
        kimlikler=[p[0] for p in plan]
        if not plan:return dict(notlar=[],yedek=None)
        yedek=tasi._yedekle(hedef_kok,yedek_dizin)
        try:
            for kimlik,sha,old,new in plan:
                res=istemci.engine(hedef_kok,['note-edit','--file','-'],dict(source=kimlik,expected_sha256=sha,edits=[dict(old=old,new=new)]))
                if res.get('status')!='written':raise BaglaHatasi('Motor notu yazmadı: '+kimlik)
            sy=istemci.engine(hedef_kok,['sync'],timeout=600)
            if sy.get('status')!='succeeded' or sy.get('conflicts'):raise BaglaHatasi('Eşitleme çakıştı.')
        except Exception as ex:
            try:tasi._geri_yukle(hedef_kok,yedek,_zaman())
            except Exception as ex2:
                raise BaglaHatasi('Bağlama yarım kaldı ve geri yükleme başarısız; yedekten elle geri yükle: '+yedek) from ex2
            raise BaglaHatasi('Bağlama yarım kaldı, her şey yedekten geri yüklendi. Yedek: '+yedek) from ex
    return dict(notlar=kimlikler,yedek=yedek)

def bagla_geri(hedef_kok:Path,yedek:Path)->str:
    hedef_kok=Path(hedef_kok);yedek=Path(yedek)
    if kes.donuk(hedef_kok):raise BaglaHatasi(kes.DONDURMA_METNI)
    if not yedek.is_file():raise BaglaHatasi('Yedek dosyası bulunamadı: '+str(yedek))
    with _kilitler(hedef_kok):
        if kes.donuk(hedef_kok):raise BaglaHatasi(kes.DONDURMA_METNI)
        try:tasi._geri_yukle(hedef_kok,yedek,_zaman())
        except Exception as ex:raise BaglaHatasi('Geri yükleme başarısız: '+str(ex)) from ex
    return str(yedek)

def _bagla_main(n)->int:
    try:
        if n.komut=='bagla-geri':
            print('Geri yüklendi: '+bagla_geri(n.hedef,n.yedek));return 0
        r=bagla(n.hedef,n.klasor,n.proje,n.yedek_dizini or n.hedef.parent/'yedekler',uygula=n.uygula)
    except (BaglaHatasi,KilitHatasi) as e:
        print(str(e),file=sys.stderr);return 1
    if not r['notlar']:print('Bağlanacak not yok.');return 0
    if not n.uygula:
        print('Kuru çalıştırma, hiçbir şey yazılmadı. Bağlanacak %d not:'%len(r['notlar']))
        for k in r['notlar']:print('  '+k)
        return 0
    print('Bağlandı: %d not. Yedek: %s'%(len(r['notlar']),r['yedek']));return 0

def _bagla_argv(argv:list[str])->list[str]:
    """Klasör adı `-` ile başladığı için argparse seçenek sanar: seçenekler öne, konumsal değerler `--` sonrasına."""
    if not argv or argv[0]!='bagla':return argv
    sec,pos,i=[],[],1
    while i<len(argv):
        t=argv[i]
        if t=='--':pos+=argv[i+1:];break
        if t in ('--hedef','--yedek-dizini') and i+1<len(argv):sec+=[t,argv[i+1]];i+=2;continue
        if t in ('--uygula','-h','--help') or t.startswith(('--hedef=','--yedek-dizini=')):sec.append(t)
        else:pos.append(t)
        i+=1
    return ['bagla']+sec+['--']+pos

def main(argv=None)->int:
    import argparse
    argv=_bagla_argv(list(sys.argv[1:] if argv is None else argv))
    ev=Path.home()
    a=argparse.ArgumentParser(prog='aktar.py')
    alt=a.add_subparsers(dest='komut',required=True)
    for ad,yardim in (('kuru','kuru çalıştırma: rapor ve plan üretir'),('uygula','onaylı raporu hedefe yazar'),('geri','uygulamayı geri alır')):
        q=alt.add_parser(ad,help=yardim)
        q.add_argument('parti')
        q.add_argument('--claude-kok',type=Path,default=ev/'.claude/projects')
        q.add_argument('--kasa',type=Path,default=ev/'Genel/ikinci-beyin/kasa')
        q.add_argument('--hedef',type=Path,default=ev/'Genel/ikinci-beyin/bekci')
        q.add_argument('--rapor-dizini',type=Path,default=None)
    for ad,yardim in (('bagla','bir claude klasörünün genel notlarını projeye bağlar (--uygula olmadan kuru)'),('bagla-geri','bağlamayı yedekten geri yükler')):
        q=alt.add_parser(ad,help=yardim)
        if ad=='bagla':
            q.add_argument('klasor');q.add_argument('proje',type=Path)
            q.add_argument('--uygula',action='store_true')
        else:q.add_argument('yedek',type=Path)
        q.add_argument('--hedef',type=Path,default=ev/'Genel/ikinci-beyin/bekci')
        q.add_argument('--yedek-dizini',type=Path,default=None)
    n=a.parse_args(argv)
    if n.komut in ('bagla','bagla-geri'):return _bagla_main(n)
    rapor=n.rapor_dizini or n.hedef/'rapor'
    try:
        if n.komut=='geri':
            d=geri(n.hedef,n.parti)
            if d:
                print('Değişen dosya var, hiçbir şey silinmedi:');[print(x) for x in d];return 2
            print('Geri alındı: '+n.parti);return 0
        k=Kaynaklar(n.claude_kok,n.kasa)
        if n.komut=='kuru':
            print(kuru(k,n.hedef,rapor,n.parti));return 0
        sonuc={}
        print(uygula(k,n.hedef,rapor,n.parti,sonuc=sonuc))
        if not sonuc.get('sync_temiz'):
            print('UYARI: dosyalar yazıldı ama motor sync başarısız ya da uyarılı; ayrıntı raporun "Uygulama uyarıları" bölümünde. '
                  'Dosyalar geri alınmadı; istersen `aktar.py geri %s` çalıştır.'%n.parti,file=sys.stderr)
            return 1
        return 0
    except (HedefDoluHatasi,DondurmaYokHatasi,RaporVarHatasi,KilitHatasi,ManifestVarHatasi,KaynakDegistiHatasi,SyncHatasi) as e:
        print(str(e),file=sys.stderr);return 1
    except FileNotFoundError as e:
        print('Dosya bulunamadı: %s'%e.filename,file=sys.stderr);return 1

if __name__=='__main__':sys.exit(main())
