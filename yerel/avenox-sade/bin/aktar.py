"""Tek seferlik hafıza aktarımı. Alt komutlar: kuru (rapor ve plan üretir, hiçbir şey taşımaz)."""
import json,os,shutil,sys,tempfile,time
from datetime import datetime
from pathlib import Path
import aktar_envanter as ae,aktar_model as am,istemci,kes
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

def _hedef_dolu(hedef:Path)->list[Path]:
    bulunan=[]
    for alt in HEDEF_ALTLAR:
        taban=hedef/'vault'/alt
        if taban.is_dir():bulunan+=sorted(taban.rglob('*.md'))
    return bulunan

def _yaz(yol:Path,metin:str,*,ustune=False):
    bayrak=os.O_WRONLY|os.O_CREAT|(os.O_TRUNC if ustune else os.O_EXCL)
    fd=os.open(yol,bayrak,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as f:
        os.fchmod(f.fileno(),0o600)
        f.write(metin)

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
    notlar=[n for n in kaynaklar if n.tur in ('claude','memory-fihrist')]
    sayfalar=[n for n in kaynaklar if n.tur=='wiki']
    ogeler:dict[str,dict]={}
    gonder:list[ae.Kaynak]=[]
    sirlar=[]
    for n in notlar:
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
    eleme_takilan=[(n.goreli,n.eleme) for n in notlar if n.tur=='claude' and n.eleme]
    emekli_gizli=[]
    gecerli:dict[str,ae.Kaynak]={}
    for p in sayfalar:
        if p.sir>0:sirlar.append((p.goreli,p.sir))
        if 'gizli' in p.eleme or 'emekli-status' in p.eleme:
            emekli_gizli.append((p.goreli,'gizli' if 'gizli' in p.eleme else str(p.on_bilgi.get('status'))))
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
        for g,p in gecerli.items():
            h=tk/'vault'/g;h.parent.mkdir(parents=True,exist_ok=True)
            h.write_text(istemci.redact(p.yol.read_text(encoding='utf-8'),durum)[0],encoding='utf-8')
        ab=any(kova[n.goreli] in ('a','b') for n in gonder)
        if gecerli and ab:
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
    bolum('Motor eleme koşuluna takılanlar',['- %s · %s'%(g,', '.join(e)) for g,e in eleme_takilan],'Bu notlar modele gitmeden arşive alınır.')
    bolum('Ekle / sayfaya kat',['- %s · %s · %s'%(a,o['karar'],_satir(o['baslik'] if o['karar']=='ekle' else o['hedef'])) for a,o in ogeler.items() if o['kaynak']=='claude' and o['karar'] in ('ekle','sayfaya-kat')])
    bolum('Sınıflandırılamayanlar',['- '+a for a in sinifsiz])
    bolum('İkili ham dosyalar (süzülmedi)',['- '+g for g in ikili])
    bolum('Arşiv (klasör bazında sayı)',['- %s · %d'%(d,c) for d,c in sorted(arsiv.items())])
    bolum('Aday ama sığmadı',['- %s · %s'%(a,_satir(ogeler[a]['ozet'])) for a in sigmadi])
    durum.mkdir(mode=0o700,exist_ok=True)
    rapor_dizini.mkdir(mode=0o700,parents=True,exist_ok=True)
    _yaz(plan_yolu,json.dumps(plan,ensure_ascii=False,indent=1))
    _yaz(rapor_yolu,'\n'.join(s))
    return rapor_yolu

def main(argv=None):
    import argparse
    ev=Path.home()
    a=argparse.ArgumentParser(prog='aktar.py')
    alt=a.add_subparsers(dest='komut',required=True)
    q=alt.add_parser('kuru',help='kuru çalıştırma: rapor ve plan üretir')
    q.add_argument('--parti',default=datetime.now().strftime('%Y%m%d'))
    q.add_argument('--claude-kok',type=Path,default=ev/'.claude/projects')
    q.add_argument('--kasa',type=Path,default=ev/'Genel/ikinci-beyin/kasa')
    q.add_argument('--hedef',type=Path,default=ev/'Genel/ikinci-beyin/bekci')
    q.add_argument('--rapor-dizini',type=Path,default=None)
    n=a.parse_args(argv)
    r=kuru(Kaynaklar(n.claude_kok,n.kasa),n.hedef,n.rapor_dizini or n.hedef/'rapor',n.parti)
    print(r)

if __name__=='__main__':main()
