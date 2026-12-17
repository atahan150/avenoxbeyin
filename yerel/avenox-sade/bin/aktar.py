"""Tek seferlik hafıza aktarımı. Alt komutlar: kuru (rapor ve plan üretir, hiçbir şey taşımaz), uygula, geri."""
import fcntl,hashlib,json,os,re,shutil,subprocess,sys,tempfile,time
from contextlib import ExitStack,contextmanager
from datetime import datetime
from pathlib import Path
import aktar_envanter as ae,aktar_model as am,istemci,kes,notlar
from aktar_envanter import Kaynaklar

SINIR=30
HEDEF_ALTLAR=('notes','wiki','arsiv','knowledge')
ONAY_TURLERI=('feedback','user')

class HedefDoluHatasi(Exception):
    def __init__(self,liste):
        self.liste=liste
        super().__init__('Hedef boş değil: '+', '.join(str(p) for p in liste))

class DondurmaYokHatasi(Exception):pass
class RaporVarHatasi(Exception):pass
class KilitHatasi(Exception):pass
class ManifestVarHatasi(Exception):pass
class SyncHatasi(Exception):pass
class OnayFazlaHatasi(Exception):
    def __init__(self,n):
        self.n=n
        super().__init__('İşaretli her-zaman satırı %d; üst sınır %d. Fazlasının işaretini kaldır.'%(n,SINIR))
class KaynakDegistiHatasi(Exception):
    def __init__(self,liste):
        self.liste=liste
        super().__init__('Kaynak kuru çalıştırmadan sonra değişti: '+', '.join(liste))
class OnayEksikHatasi(Exception):
    def __init__(self,liste):
        self.liste=liste
        super().__init__('Onaysız sır satırı var: '+', '.join(liste))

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

def _baslik(n:ae.Kaynak)->str:
    ob=n.on_bilgi or {}
    return str(ob.get('name') or ob.get('title') or Path(n.goreli).stem)

def kuru(k:Kaynaklar,hedef_kok:Path,rapor_dizini:Path,parti:str,*,calistir=None,kok:Path=Path('/'))->Path:
    hedef_kok=Path(hedef_kok);rapor_dizini=Path(rapor_dizini)
    dolu=_hedef_dolu(hedef_kok)
    if dolu:raise HedefDoluHatasi(dolu)
    if not kes.donuk(hedef_kok):raise DondurmaYokHatasi('Yazma dondurulmadan kuru çalıştırma yapılmaz.')
    plan_yolu=hedef_kok/'state'/('aktarim-%s-plan.json'%parti)
    rapor_yolu=rapor_dizini/('aktarim-raporu-%s.md'%parti)
    if plan_yolu.exists() or rapor_yolu.exists():raise RaporVarHatasi('Bu parti için plan ya da rapor var: '+parti)
    durum=hedef_kok/'state'
    kaynaklar,atlanan=ae.envanter(k,durum,kok)
    atiflar=ae.kasa_atiflari(k.kasa,claude_kok=k.claude_kok)
    kv=ae.kovalar(kaynaklar,ae.ESIK,atiflar)
    kova={n.goreli:ad for ad,l in kv.items() for n in l}
    claude_notlari=[n for n in kaynaklar if n.tur in ('claude','memory-fihrist')]
    sayfalar=[n for n in kaynaklar if n.tur=='wiki']
    ogeler:dict[str,dict]={}
    gonder:list[ae.Kaynak]=[]
    sirlar=[]
    for n in claude_notlari:
        o={'kaynak':n.tur,'klasor':n.klasor,'kova':kova.get(n.goreli),'mtime':n.mtime,'proje_yolu':n.proje}
        if n.sir>0:
            sirlar.append((n.goreli,n.sir));o.update(karar='arsiv-maskeli',sir=n.sir)
        elif n.tur=='memory-fihrist':o.update(karar='arsiv',gerekce='memory fihristi')
        elif n.eleme:o.update(karar='arsiv',gerekce='eleme: '+', '.join(n.eleme))
        elif kova[n.goreli]=='c' and not ((n.on_bilgi or {}).get('type') in ONAY_TURLERI or n.fihristte):
            o.update(karar='arsiv',gerekce='c kovası: kural niteliği yok')
        else:gonder.append(n)
        ogeler[n.goreli]=o
    for n in kaynaklar:
        if n.tur=='raw' and n.sir>0:sirlar.append((n.goreli,n.sir))
    eleme_takilan=[(n.goreli,n.eleme) for n in claude_notlari if n.tur=='claude' and n.eleme]
    eleme_takilan+=[(p.goreli,['hassas-klasor']) for p in sayfalar if 'hassas-klasor' in p.eleme]
    emekli_gizli=[]
    gecerli:dict[str,ae.Kaynak]={}
    for p in sayfalar:
        if p.sir>0:sirlar.append((p.goreli,p.sir))
        if 'gizli' in p.eleme or 'emekli-status' in p.eleme:
            emekli_gizli.append((p.goreli,'gizli' if 'gizli' in p.eleme else str(notlar.durum_degeri(p.on_bilgi))))
        if not p.eleme:gecerli[p.goreli]=p
    maske={g:istemci.redact(p.govde,durum)[0] for g,p in gecerli.items()}
    sayac={'cagri':0,'yakin':0,'yakin_sure':0.0}
    gercek=calistir or am.calistir_opus
    def say(sistem,girdi):
        sayac['cagri']+=1;return gercek(sistem,girdi)
    def yakin(tk,n):
        t=time.monotonic();sayac['yakin']+=1
        try:return ae.en_yakin(tk,n)
        finally:sayac['yakin_sure']+=time.monotonic()-t
    t0=time.monotonic()
    gecici=tempfile.mkdtemp(prefix='aktar-kuru-')
    try:
        tk=Path(gecici)
        ab=any(kova[n.goreli] in ('a','b') for n in gonder)
        if gecerli and ab:
            for g,p in gecerli.items():
                h=tk/'vault'/g;h.parent.mkdir(parents=True,exist_ok=True)
                h.write_text(istemci.redact(p.yol.read_text(encoding='utf-8'),durum)[0],encoding='utf-8')
            istemci.engine(tk,['init'],timeout=120)
            istemci.engine(tk,['sync'],timeout=600)
        girdi=[]
        for n in gonder:
            ob=n.on_bilgi or {}
            g={'id':n.goreli,'kova':kova[n.goreli],'baslik':_baslik(n),'aciklama':str(ob.get('description') or ''),'tur':ob.get('type'),'metin':istemci.redact(n.govde,durum)[0]}
            if kova[n.goreli] in ('a','b') and gecerli and ab:
                g['adaylar']=[{'kimlik':y,'metin':maske[y]} for y in yakin(tk,n) if y in maske]
            girdi.append(g)
        gid={x.goreli:x for x in gonder}
        sonuc=am.siniflandir_not(girdi,calistir=say,gecerli_hedefler=set(gecerli))
        for r in sonuc:
            n=gid[r['id']];o=ogeler[n.goreli]
            o.update({a:r.get(a) for a in ('karar','yukle','kapsam','baslik','ozet','hedef','ekle_metni','gerekce') if a in r})
            if o.get('kapsam')=='proje' and not n.proje:o['kapsam']='genel'
            if o.get('kapsam')=='proje':o['proje']=n.proje
            else:o['proje']=None
        zaten:dict[str,list[str]]={g:[] for g in gecerli}
        for anahtar,hedefler in sorted(atiflar.items()):
            o=ogeler.get(anahtar)
            if not o or o.get('kova')!='c' or o.get('karar')!='ekle' or o.get('yukle')!='her-zaman':continue
            for s in hedefler:
                if s in zaten and o['baslik'] not in zaten[s]:zaten[s].append(o['baslik'])
        kgirdi=[{'id':g,'metin':maske[g],'zaten_aday':zaten[g]} for g in gecerli]
        for r in am.kurallari_cikar(kgirdi,calistir=say):
            p=gecerli[r['id']]
            if r.get('karar')=='siniflandirilamadi':
                ogeler[p.goreli]={'kaynak':'wiki','karar':'siniflandirilamadi'};continue
            kap,proje=ae.kasa_kapsami(p,atiflar,kok)
            for i,kr in enumerate(r['kurallar']):
                py=kr['kapsam']=='proje' and kap=='proje'
                ogeler['%s#%d'%(p.goreli,i)]={'kaynak':'wiki-kural','karar':'kural','sayfa':p.goreli,'baslik':kr['baslik'],'kural_metni':kr['kural_metni'],
                    'ozet':kr['ozet'],'kapsam':'proje' if py else 'genel','proje':proje if py else None,'mtime':p.mtime}
    finally:
        shutil.rmtree(gecici,ignore_errors=True)
    sure=time.monotonic()-t0
    adaylar=[a for a,o in ogeler.items() if (o.get('karar')=='kural') or (o.get('karar')=='ekle' and o.get('yukle')=='her-zaman')]
    adaylar.sort(key=lambda a:(0 if ogeler[a]['kaynak']=='claude' else 1,-ogeler[a]['mtime']))
    onay,sigmadi=adaylar[:SINIR],adaylar[SINIR:]
    arsiv={}
    for o in ogeler.values():
        if o['kaynak'] in ('claude','memory-fihrist') and o['karar'] in ('arsiv','arsiv-maskeli'):
            arsiv[o['klasor']]=arsiv.get(o['klasor'],0)+1
    ikili=[n.goreli for n in kaynaklar if n.tur=='raw' and n.ikili]
    sinifsiz=[a for a,o in ogeler.items() if o['karar']=='siniflandirilamadi']
    plan={'parti':parti,'olusturma':datetime.now().astimezone().isoformat(),'sha_envanteri':ae.sha_envanteri(kaynaklar),
          'ogeler':ogeler,'her_zaman_onay':onay,'her_zaman_sigmadi':sigmadi,'sirlar':dict(sirlar),'eleme_takilan':dict(eleme_takilan),
          'emekli_gizli':dict(emekli_gizli),'ikili':ikili,'atlanan':[str(p) for p in atlanan],'arsiv_sayilari':arsiv}
    s=[]
    s+=['# Aktarım raporu '+parti,'','## Sayılar','']
    s+=['- Claude notu: %d (a: %d, b: %d, c: %d)'%(sum(map(len,kv.values())),len(kv['a']),len(kv['b']),len(kv['c'])),
        '- Kasa wiki sayfası: %d'%len(sayfalar),'- Ham dosya: %d (ikili: %d)'%(sum(1 for n in kaynaklar if n.tur=='raw'),len(ikili)),
        '- Model çağrısı: %d'%sayac['cagri'],'- Süre: %.1f sn'%sure,'- en_yakin çağrısı: %d'%sayac['yakin'],'- en_yakin süresi: %.1f sn'%sayac['yakin_sure'],'']
    def bolum(ad,satirlar,not_=None):
        s.extend(['## '+ad,''])
        if not_:s.extend([not_,''])
        s.extend(satirlar or ['(yok)']);s.append('')
    bolum('Her zaman adayları',['- [ ] %s · %s'%(a,_satir(ogeler[a]['ozet'])) for a in onay],
          'İlk %d aday. [x] koyduğun her satır her-zaman olur; özeti satırda düzeltebilirsin.'%SINIR)
    bolum('Sır nedeniyle maskelenenler',['- [ ] %s · %d işaret'%(g,c) for g,c in sirlar],'[x] = maskeli haliyle aktarılmasını onaylıyorum. Onaysız satır varsa uygulama durur.')
    bolum('Emekli/gizli işaretli kasa sayfaları',['- [ ] %s · %s · etkin yap'%(g,d) for g,d in emekli_gizli],
          '[x] = etkin; işaretsiz = arşiv. Gizli işaretli sayfada [x] yalnız `durum: etkin` yazar, gizlilik işaretini kaldırmaz (motor aramaya yine almaz).')
    bolum('Motor eleme koşuluna takılanlar',['- %s · %s'%(g,', '.join(e)) for g,e in eleme_takilan],'Claude notları modele gitmeden arşive alınır; kasa sayfaları (hassas klasör) aktarılır ama kural çıkarımına girmez.')
    bolum('Ekle / sayfaya kat',['- %s · %s · %s'%(a,o['karar'],_satir(o['baslik'] if o['karar']=='ekle' else o['hedef'])) for a,o in ogeler.items() if o['kaynak']=='claude' and o['karar'] in ('ekle','sayfaya-kat')])
    bolum('Sınıflandırılamayanlar',['- '+a for a in sinifsiz])
    bolum('İkili ham dosyalar (süzülmedi)',['- '+g for g in ikili])
    bolum('Arşiv (klasör bazında sayı)',['- %s · %d'%(d,c) for d,c in sorted(arsiv.items())])
    bolum('Aday ama sığmadı',['- [ ] %s · %s'%(a,_satir(ogeler[a]['ozet'])) for a in sigmadi],
          'Sahip seçer: [x] koyduğun satır da her-zaman olur. İşaretli toplam (yukarıdakilerle) en çok %d olabilir.'%SINIR)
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

def _onaylar(rapor:Path,plan:dict)->dict[str,dict[str,tuple[bool,str]]]:
    """Rapordaki onay satırları: bölüm -> {anahtar: (işaretli, anahtardan sonraki metin)}."""
    anahtarlar={'her':list(plan['her_zaman_onay'])+list(plan.get('her_zaman_sigmadi') or []),'sir':list(plan['sirlar']),'emekli':list(plan['emekli_gizli'])}
    onek={'Her zaman adayları':'her','Aday ama sığmadı':'her','Sır nedeniyle maskelenenler':'sir','Emekli/gizli işaretli kasa sayfaları':'emekli'}
    sonuc={'her':{},'sir':{},'emekli':{}};kimlik=None
    for satir in Path(rapor).read_text(encoding='utf-8').splitlines():
        if satir.startswith('## '):kimlik=onek.get(satir[3:].strip());continue
        m=_KUTU.match(satir)
        if not kimlik or not m:continue
        aday=[a for a in anahtarlar[kimlik] if m[2].startswith(a+' · ')]
        if aday:
            a=max(aday,key=len);sonuc[kimlik][a]=(m[1] in 'xX',m[2][len(a)+3:].strip())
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
        eksik=[a for a in plan['sirlar'] if not onay['sir'].get(a,(False,))[0]]
        if eksik:raise OnayEksikHatasi(eksik)
        isaretli_her=sum(1 for v in onay['her'].values() if v[0])
        if isaretli_her>SINIR:raise OnayFazlaHatasi(isaretli_her)
        uyarilar:list[str]=[]
        atiflar=ae.kasa_atiflari(k.kasa,claude_kok=k.claude_kok)
        sha_kaynak={n.goreli:n.sha256 for n in kaynaklar}
        def bayt(n:ae.Kaynak)->bytes:
            b=n.yol.read_bytes()
            if hashlib.sha256(b).hexdigest()!=sha_kaynak[n.goreli]:raise KaynakDegistiHatasi([n.goreli])
            return b
        def maske(b:bytes)->str:return istemci.redact(b.decode('utf-8'),durum)[0]
        ogeler=plan['ogeler']
        isaretli=lambda b,a:onay[b].get(a,(False,''))[0]
        # sayfaya-kat cümleleri, hedef sayfaya göre
        sayfalar={n.goreli:n for n in kaynaklar if n.tur=='wiki'}
        ekler:dict[str,list[str]]={}
        for a,o in ogeler.items():
            if o.get('kaynak')!='claude' or o.get('karar')!='sayfaya-kat':continue
            h=o.get('hedef')
            if h not in sayfalar:uyarilar.append('- sayfaya-kat atlandı (hedef sayfa yok): %s -> %s'%(a,h));continue
            if h in plan['emekli_gizli'] and not isaretli('emekli',h):
                uyarilar.append('- sayfaya-kat atlandı (hedef sayfa arşive gitti): %s -> %s'%(a,h));continue
            ekler.setdefault(h,[]).append('- %s (kaynak: %s)'%(_satir(istemci.redact(o['ekle_metni'],durum)[0]),a))
        def wiki_metni(n:ae.Kaynak)->str:
            metin=maske(bayt(n))
            kap,proje=ae.kasa_kapsami(n,atiflar,kok)
            al={'kapsam':kap,'proje':proje,'yukle':'arandiginda','aktarim':parti}
            if n.goreli in plan['emekli_gizli']:
                st=notlar.durum_degeri(n.on_bilgi)
                if isaretli('emekli',n.goreli):
                    al['durum']='etkin'
                    if notlar.emekli_kaydi(n.on_bilgi):al['onceki_status']=str(st);al['status']=None
                else:
                    al.update(durum='arsiv',status='arsiv',onceki_status=None if st is None else str(st))
            else:al['durum']='etkin'
            try:metin=notlar.on_bilgi_yaz(metin,al)
            except ValueError:
                uyarilar.append('- bozuk ön bilgi, yeni blok eklendi: '+n.goreli);metin=_taze(metin,al)
            if n.goreli in ekler:metin=metin.rstrip('\n')+'\n\n## Aktarımda eklenenler\n\n'+'\n'.join(ekler[n.goreli])+'\n'
            return metin
        def ham(n:ae.Kaynak)->bytes:
            b=bayt(n)
            return b if n.ikili else maske(b).encode('utf-8')
        kullanilan:set[str]=set()
        def dosya_adi(baslik:str)->str:
            a=notlar.dosya_adi(baslik);govde=a[:-3];c=a;i=1
            while c.lower() in kullanilan:i+=1;c='%s (%d).md'%(govde,i)
            kullanilan.add(c.lower());return c
        def govde_al(n:ae.Kaynak)->str:
            m=maske(bayt(n))
            try:ob,g=notlar.parse(m)
            except ValueError:return m
            return g if isinstance(ob,dict) else m
        def not_metni(baslik,govde,yukle,ozet,kapsam,proje,kaynak)->str:
            al={'title':baslik,'kapsam':kapsam,'proje':proje if kapsam=='proje' else None,'yukle':yukle,'ozet':ozet if yukle=='her-zaman' else None,
                'durum':'etkin','kaynak':[kaynak],'aktarim':parti}
            return _taze(istemci.redact(govde,durum)[0],al)
        def ozet_sec(a,o)->str:
            _,yaz=onay['her'].get(a,(False,''))
            if yaz and len(yaz)<=120:return yaz
            if yaz:uyarilar.append('- özet 120 karakteri aştı, planlanan özet kullanıldı: '+a)
            return o['ozet']
        def isler():
            for n in kaynaklar:
                if n.tur=='wiki':yield 'vault/'+n.goreli,(lambda n=n:wiki_metni(n)),n.goreli
            for n in kaynaklar:
                if n.tur=='raw':yield 'vault/'+n.goreli,(lambda n=n:ham(n)),n.goreli
            gov={n.goreli:n for n in kaynaklar}
            for a,o in ogeler.items():
                kar=o.get('karar')
                if kar=='kural':
                    if not isaretli('her',a):continue
                    yield 'vault/notes/'+dosya_adi(o['baslik']),(lambda a=a,o=o:not_metni(o['baslik'],o['kural_metni'],'her-zaman',ozet_sec(a,o),o['kapsam'],o.get('proje'),o['sayfa'])),o['sayfa']
                elif o.get('kaynak')=='claude' and kar=='ekle':
                    if o['yukle']=='her-zaman' and isaretli('her',a):yukle,ozet='her-zaman',ozet_sec(a,o)
                    elif o['kova'] in ('a','b'):yukle,ozet='arandiginda',None
                    else:continue
                    yield 'vault/notes/'+dosya_adi(o['baslik']),(lambda a=a,o=o,y=yukle,oz=ozet:not_metni(o['baslik'],govde_al(gov[a]),y,oz,o['kapsam'],o.get('proje'),a)),a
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
                    metin=maske(bayt(n))
                    try:return notlar.on_bilgi_yaz(metin,al)
                    except ValueError:
                        uyarilar.append('- bozuk ön bilgi, yeni blok eklendi: '+n.goreli);return _taze(metin,al)
                yield 'vault/arsiv/claude/%s/%s'%(klasor,n.yol.name),arsiv_metni,n.goreli
        # 1. geçiş: bütün yollar ve son baytlar bellekte hazırlanır; hata olursa hiçbir şey yazılmaz
        hazir=[];gorulen:set[str]=set()
        for goreli_hedef,uret,kaynak in isler():
            yol=_hedef_yol(hedef_kok,goreli_hedef)
            if yol.exists() or yol.is_symlink() or str(yol) in gorulen:raise FileExistsError(str(yol))
            gorulen.add(str(yol))
            veri=uret()
            veri=veri if isinstance(veri,bytes) else veri.encode('utf-8')
            hazir.append((goreli_hedef,yol,veri,hashlib.sha256(veri).hexdigest(),kaynak))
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

def main(argv=None)->int:
    import argparse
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
    n=a.parse_args(argv)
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
    except (HedefDoluHatasi,DondurmaYokHatasi,RaporVarHatasi,KilitHatasi,ManifestVarHatasi,KaynakDegistiHatasi,OnayEksikHatasi,OnayFazlaHatasi,SyncHatasi) as e:
        print(str(e),file=sys.stderr);return 1
    except am.KotaHatasi as e:
        print('Model kotası ya da sınırı doldu (%s); sonra yeniden dene. Hiçbir şey yazılmadı.'%e,file=sys.stderr);return 2
    except FileNotFoundError as e:
        print('Dosya bulunamadı: %s'%e.filename,file=sys.stderr);return 1

if __name__=='__main__':sys.exit(main())
