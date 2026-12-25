"""Yerel gece paneli: sahibin gecenin kararlarını görüp geri aldığı, önerileri karara bağladığı küçük sayfa."""
import sys, os, re, json, time, html, hashlib, secrets, socket, fcntl, difflib, subprocess
from http.cookies import SimpleCookie
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote
sys.path.insert(0,str(Path(__file__).resolve().parent))
import gece_kayit, gece, havuz, kes, notlar
import aktar_envanter as ae
from istemci import redact

BOSTA_SN=1800
KOK=Path('/')  # claude klasör adlarının çözüldüğü kök (sınavlarda değişir)
GOVDE_SINIR=64*1024
PANEL_GECE=7
MESGUL='Bekçi meşgul, biraz sonra yeniden dene.'
BIRIM='avenox-panel.service'
ESC=lambda v:html.escape(str(v),quote=True)

def _sha(raw):return hashlib.sha256(raw).hexdigest()

# --- veri ---
def geceler(root):
    """En yeni 7 gece, yeniden eskiye; özeti olmayan (yarıda kalmış) koşular satırlarından özetlenir."""
    def zaman(x):
        z=x.get('zaman')
        return z if isinstance(z,(int,float)) and not isinstance(z,bool) else 0
    ozetler,karar={},{}
    for x in gece_kayit.satirlar(root):
        if not isinstance(x,dict) or not isinstance(x.get('kosu'),str) or not x['kosu']:continue
        if x.get('tur')=='ozet':ozetler.setdefault(x['kosu'],[]).append(x)
        else:karar.setdefault(x['kosu'],[]).append(x)
    adaylar=[max(v,key=zaman) for v in ozetler.values()]
    for kosu,v in karar.items():
        if kosu in ozetler:continue
        sayilar=dict.fromkeys(gece.SAYILAR,0)
        sayilar['taranan']=len(v);sayilar['durduruldu']=1
        for x in v:
            durum=x.get('durum')
            k=x.get('karar') if durum=='uygulandi' else gece.DURUM_SAYAC.get(durum)
            if k in sayilar:sayilar[k]+=1
        adaylar.append(dict(kosu=kosu,tur='ozet',zaman=max(zaman(x) for x in v),sayilar=sayilar,yarida=True))
    adaylar.sort(key=zaman,reverse=True)
    return adaylar[:PANEL_GECE]

def _fark(root,r):
    """Kısaltma kaydı için eski/şimdiki fark metni ya da açıklama; (metin, fark_mi)."""
    try:
        yol=(Path(root)/r['eski_dosya']).resolve()
        yol.relative_to((Path(root)/'state/gece/eski').resolve())
        eski=yol.read_bytes()
        simdi=notlar.oku(Path(root)/'vault',r['kimlik']).yol.read_bytes()
    except Exception:return 'Fark okunamadı.',False
    if _sha(simdi)!=r.get('sonuc_sha'):return 'Not sonradan değişti.',False
    satirlar=difflib.unified_diff(eski.decode('utf-8','replace').splitlines(),simdi.decode('utf-8','replace').splitlines(),'eski','şimdiki',lineterm='')
    return '\n'.join(satirlar) or 'Fark yok.',True

def _not(root,kimlik):
    try:return notlar.oku(Path(root)/'vault',kimlik)
    except Exception:return None

def _arsiv_notu(root,r):
    """Arşiv kaydı için güncel durum ya da arşivlenen notun eski metni (katlanmış)."""
    try:
        n=notlar.oku(Path(root)/'vault',r['kimlik'])
        arsivde=notlar.arsivde(n)
        simdi=_sha(n.yol.read_bytes())
    except Exception:return '<p class="soluk">Not okunamadı.</p>'
    if not arsivde:return '<p class="soluk">Not arşivde değil.</p>'
    if simdi!=r.get('sonuc_sha'):return '<p class="soluk">Not sonradan değişti.</p>'
    try:
        yol=(Path(root)/r['eski_dosya']).resolve()
        yol.relative_to((Path(root)/'state/gece/eski').resolve())
        eski=yol.read_bytes().decode('utf-8','replace')
    except Exception:return '<p class="soluk">Eski metin okunamadı.</p>'
    try:eski=notlar.parse(eski)[1].strip('\n')
    except Exception:pass
    return f'<details class="eski"><summary>Arşivlenen not</summary><pre>{ESC(eski)}</pre></details>'

def _geri_alinabilir(r):
    return r.get('durum') in ('uygulandi','hata') and r.get('karar') in ('kisalt','arsiv') and r.get('eski_dosya') and r.get('sonuc_sha') and r.get('id')

def _geri_taze_mi(root,r):
    """Geri alma düğmesi için salt okunur denetim (gece.geri_al ile aynı ölçüt): not sonradan değişmediyse True."""
    try:
        n=notlar.oku(Path(root)/'vault',r['kimlik'])
        simdi=_sha(n.yol.read_bytes())
        if r.get('karar')=='arsiv' and not notlar.arsivde(n):return False
        if r.get('karar')=='kisalt':
            eski=(Path(root)/r['eski_dosya']).resolve()
            eski.relative_to((Path(root)/'state/gece/eski').resolve())
            eski.read_bytes()
    except Exception:return False
    return simdi==r.get('sonuc_sha')

# --- okunur metinler ---
def _yol_kisalt(yol):
    """Ev dizinini `~` ile kısaltır."""
    y=str(yol);ev=str(Path.home()).rstrip('/')
    if ev and y==ev:return '~'
    return '~'+y[len(ev):] if ev and y.startswith(ev+'/') else y

def _yer(n,onbellek):
    """Notun geldiği yer: proje yolu, claude klasörü, ortak kasa ya da kimliğin klasörü."""
    if n.proje:return _yol_kisalt(n.proje)
    p=n.kimlik.split('/')
    if len(p)>=4 and p[0] in ('notes','arsiv') and p[1]=='claude':
        kod=p[2]
        if kod not in onbellek:
            try:y=ae.klasor_yolu(kod,KOK)
            except Exception:y=None
            onbellek[kod]=_yol_kisalt(y) if y else kod+' (klasör bulunamadı)'
        return onbellek[kod]
    if p[0]=='wiki':return 'Ortak kasa · wiki'+('/'+p[1] if len(p)>2 else '')
    return '/'.join(p[:-1]) or n.kimlik

def _kapsam_metni(n):
    if n.kapsam=='proje':return f'Yalnız {_proje_adi(n.proje) if n.proje else "bir"} projesi'
    if n.kapsam=='gun':return 'Yalnız bugün'
    return 'Tüm projeler'

def _kaynak_satiri(n,onbellek,kayit=None,kosu=None):
    """Kartın ve not sayfasının soluk kaynak satırı; kayıt verilirse sonuna tam not bağlantısı eklenir."""
    yukleme='Her oturumda yüklenir' if n.yukle=='her-zaman' else 'Aranınca bulunur'
    metin=f'Geldiği yer: {ESC(_yer(n,onbellek))} · Kapsam: {ESC(_kapsam_metni(n))} · {ESC(yukleme)}'
    if kayit:
        url='/not?kayit='+quote(str(kayit),safe='')+('&gece='+quote(str(kosu),safe='') if kosu else '')
        metin+=f' · <a href="{ESC(url)}">Notun tamamını gör</a>'
    return f'<p class="soluk kaynak">{metin}</p>'

def _proje_adi(proje,kapsam=None):
    """Projenin kısa adı: yolun son parçası; genel kapsam ya da proje yoksa 'Genel'."""
    if kapsam=='genel' or not proje:return 'Genel'
    return Path(str(proje)).name or str(proje)

_BIRLER={1:('i',0),2:('i',1),3:('ü',0),4:('ü',0),5:('i',0),6:('ı',1),7:('i',1),8:('i',0),9:('u',0)}
_ONLAR={1:('u',0),2:('i',1),3:('u',0),4:('ı',0),5:('i',1),6:('ı',0),7:('i',0),8:('i',0),9:('ı',0)}

def _uyum(n):
    """Sayının okunuşunun son ünlüsüne göre iyelik ünlüsü ve sayının ünlüyle bitip bitmediği."""
    if n==0:return 'ı',0
    if n%10:return _BIRLER[n%10]
    if n%100:return _ONLAR[n//10%10]
    return ('i',0) if n%1000==0 else ('ü',0)

def _ek(n,tur):
    """Sayıya kesme işaretiyle iyelik ('i'), yönelme ('ne') ya da bulunma ('nde') eki: 16'sı, 64'üne, 3'ünde."""
    v,sesli=_uyum(n)
    p=('s' if sesli else '')+v
    e='a' if v in 'ıu' else 'e'
    return f"{n}'{ {'iyelik':p,'yonelme':p+'n'+e,'bulunma':p+'nd'+e}[tur] }"

def _sayi(v):
    return v if isinstance(v,int) and not isinstance(v,bool) and v>0 else 0

def _cumle(g):
    """Gecenin tek cümlelik özeti (tarihsiz); yarım kalan bakımı tamamlanmış gibi göstermez."""
    sy=g.get('sayilar') if isinstance(g.get('sayilar'),dict) else {}
    c=lambda k:_sayi(sy.get(k))
    taranan=c('taranan')
    bakilan=sum(c(k) for k in ('dokunma','kisalt','arsiv','atlanan','hata','private'))  # kota: okunmadı
    yarim=bool(g.get('yarida')) or bool(c('durduruldu')) or bakilan<taranan or bool(c('kota'))
    parcalar=[]
    if bakilan:
        parcalar=[f"{_ek(c('dokunma'),'yonelme')} dokunulmadı"]
        if c('kisalt'):parcalar.append(f"{_ek(c('kisalt'),'iyelik')} düzeltildi")
        for k,tur,m in (('arsiv','iyelik','arşivlendi'),('atlanan','iyelik','atlandı'),('kota','bulunma','kota doldu'),('hata','bulunma','hata'),('private','iyelik','gizli olduğu için okunmadı')):
            if c(k):parcalar.append(f'{_ek(c(k),tur)} {m}')
    if not bakilan and c('kota'):parcalar=[f"{_ek(c('kota'),'bulunma')} kota doldu"]
    ayrinti=f": {', '.join(parcalar)}" if parcalar else ''
    if taranan==0 and not bakilan:s='Gözden geçirilen not yok.'
    elif yarim:s=f"{taranan} not seçildi, {_ek(bakilan,'iyelik')} gözden geçirildi{ayrinti}."
    else:s=f"{taranan} not gözden geçirildi{ayrinti}."
    if yarim:
        if c('kota'):s+=' Kullanım sınırı dolduğu için bakım yarıda kaldı.'
        elif g.get('yarida'):s+=' Bakım yarıda kaldı.'
        elif c('durduruldu'):s+=' Bakım durduruldu.'
        else:s+=' Bakım yarıda kaldı.'
    return s

# --- alan alan fark ---
GOVDE_METIN_SINIR=4000

def _kelime_farki(a,b):
    """İki metnin kelime düzeyinde farkı: (önce_html, sonra_html); silinenler <del>, eklenenler <ins>."""
    ta,tb=re.findall(r'\s+|\S+',a),re.findall(r'\s+|\S+',b)
    o,s=[],[]
    for op,i1,i2,j1,j2 in difflib.SequenceMatcher(None,ta,tb,autojunk=False).get_opcodes():
        x,y=''.join(ta[i1:i2]),''.join(tb[j1:j2])
        if op=='equal':o.append(ESC(x));s.append(ESC(y))
        else:
            if x:o.append(f'<del>{ESC(x)}</del>')
            if y:s.append(f'<ins>{ESC(y)}</ins>')
    return ''.join(o),''.join(s)

def _paragraflar(m):
    return [p for p in re.split(r'\r?\n[ \t]*\r?\n',m.strip()) if p.strip()]

UZUN_SILINTI=400
ONIZLEME=300

def _onsonra(once,sonra,sinif,once_duz=None,silinen=None):
    """Önce/Sonra blokları; boş taraf gösterilmez. once_duz: Önce'nin düz metni; 400 karakterden uzunsa özet + katlanmış tam metin."""
    bl=[]
    if once:
        duz=(once_duz or '').strip()
        if (len(duz) if silinen is None else silinen)>UZUN_SILINTI:
            ilk=duz[:ONIZLEME]
            if ' ' in ilk:ilk=ilk.rsplit(' ',1)[0]
            ic=f'<div class="m">{ESC(ilk)}…</div><details class="tam"><summary>Eski metnin tamamını göster</summary><div class="m">{once}</div></details>'
            bl.append(f'<div class="once uzun"><span class="et">Önce</span>{ic}</div>')
        else:bl.append(f'<div class="once"><span class="et">Önce</span><div class="m">{once}</div></div>')
    if sonra:bl.append(f'<div class="sonra"><span class="et">Sonra</span><div class="m">{sonra}</div></div>')
    return f'<div class="degisim {sinif}">{"".join(bl)}</div>'

def _alan_blogu(ad,eski,yeni):
    yok='<span class="soluk">(yok)</span>'
    return f'<div class="alan"><h4>{ESC(ad)}</h4>{_onsonra(ESC(eski) if eski else yok,ESC(yeni) if yeni else yok,"satir",eski,len((eski or '').strip()))}</div>'

def _govde_blogu(eski,yeni):
    """Yalnız değişen paragraflar, kelime düzeyinde vurgulu."""
    a,b=_paragraflar(eski),_paragraflar(yeni)
    kalan=GOVDE_METIN_SINIR;degismeyen=0;bloklar=[];kesildi=False
    for op,i1,i2,j1,j2 in difflib.SequenceMatcher(None,a,b,autojunk=False).get_opcodes():
        if op=='equal':degismeyen+=i2-i1;continue
        x,y=a[i1:i2],b[j1:j2]
        ciftler=list(zip(x,y)) if x and len(x)==len(y) else [('\n\n'.join(x),'\n\n'.join(y))]
        for p,q in ciftler:
            if kalan<=0:kesildi=True;break
            if len(p)+len(q)>kalan:
                h=max(kalan//2,1)
                if not p:q=q[:kalan]
                elif not q:p=p[:kalan]
                else:p,q=p[:h],q[:h]
                kesildi=True
            kalan-=len(p)+len(q)
            o,n=_kelime_farki(p,q)
            silinen=sum(len(html.unescape(m)) for m in re.findall(r'<del>(.*?)</del>',o,re.S))
            bloklar.append(_onsonra(o,n,'govde',p,silinen))
        if kesildi:break
    s=['<div class="alan"><h4>Metin</h4>']+bloklar
    if kesildi:s.append('<p class="soluk">(devamı kısaltıldı)</p>')
    if degismeyen:s.append(f'<p class="soluk">… {degismeyen} paragraf değişmedi</p>')
    return ''.join(s)+'</div>'

def _duzeltme(root,r):
    """Düzeltme kaydının rozetleri ve okunur fark kutusu: ([(sinif,metin)], html). Ayrıştırılamazsa eski düz fark."""
    metin,fark=_fark(root,r)
    if not fark:return [],f'<p class="soluk">{ESC(metin)}</p>'
    try:
        eski=(Path(root)/r['eski_dosya']).resolve().read_bytes().decode('utf-8','replace')
        ob,eg=notlar.parse(eski)
        if not isinstance(ob,dict):raise ValueError('ön bilgi sözlük değil')
        n=notlar.oku(Path(root)/'vault',r['kimlik'])
        yob,ygovde=notlar.parse(n.yol.read_text(encoding='utf-8'))
        if not isinstance(yob,dict):raise ValueError('ön bilgi sözlük değil')
        s=lambda d,k:d.get(k) if isinstance(d.get(k),str) else ''
        rozet,kutu=[],[]
        if s(ob,'title')!=s(yob,'title'):
            rozet.append(('dikkat','Başlık düzeltildi'));kutu.append(_alan_blogu('Başlık',s(ob,'title'),s(yob,'title')))
        if s(ob,'ozet')!=s(yob,'ozet'):
            rozet.append(('dikkat','Özet düzeltildi'));kutu.append(_alan_blogu('Özet',s(ob,'ozet'),s(yob,'ozet')))
        if eg!=ygovde:
            d=len(ygovde)-len(eg)
            rozet.append(('dikkat',f'Metin kısaldı (−{-d} karakter)' if d<0 else f'Metin değişti (+{d} karakter)' if d>0 else 'Metin değişti'))
            kutu.append(_govde_blogu(eg,ygovde))
    except Exception:return [],f'<pre>{ESC(metin)}</pre>'
    if not rozet:return [],'<p class="soluk">Fark yok.</p>'
    return rozet,''.join(kutu)

# --- sayfa ---
CSS="""
:root{--zemin:#0a0e14;--panel:#161b22;--panel-2:#1c2026;--cizgi:#30363d;--metin:#dfe2eb;--soluk:#8b949e;--limon:#f9d71c;--limon-koyu:#f5c518;--yesil:#67df70;--kirmizi:#ffb4ab;--mavi:#8ab4f8;
--yazi:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace}
*{box-sizing:border-box}
html,body{margin:0;background:var(--zemin);color:var(--metin);font:14px/1.5 var(--yazi)}
a{color:var(--limon)}
button,input{font:inherit;color:inherit}
button{background:var(--panel-2);color:var(--metin);border:1px solid var(--cizgi);border-radius:4px;padding:10px 16px;min-height:44px;font-weight:600;cursor:pointer}
button:hover{border-color:var(--limon);color:var(--limon)}
button.ana{background:var(--limon);border-color:var(--limon);color:var(--zemin)}
button.ana:hover{background:var(--limon-koyu);border-color:var(--limon-koyu);color:var(--zemin)}
button:disabled{opacity:.5;cursor:not-allowed}
input[type=text]{background:var(--zemin);border:1px solid var(--cizgi);border-radius:4px;padding:10px;min-height:44px;width:100%}
input:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--limon);outline-offset:1px}
.kabuk{display:grid;grid-template-columns:200px 1fr;min-height:100vh}
.yan{background:var(--zemin);border-right:1px solid var(--cizgi);padding:16px 12px;display:flex;flex-direction:column;gap:16px;position:sticky;top:0;height:100vh;overflow-y:auto}
.marka strong{font-size:18px;color:var(--limon);display:block}
.marka small{display:block;color:var(--soluk);font-family:var(--mono);font-size:13px}
.yan nav{display:flex;flex-direction:column;gap:2px}
.yan nav a{color:var(--metin);text-decoration:none;padding:10px;min-height:44px;display:flex;align-items:center;border-radius:4px}
.yan-alt{margin-top:auto;color:var(--soluk);font-size:13px}.sayfa-alt{display:none;color:var(--soluk);font-size:13px;padding:0 14px 20px}
.yan nav a:hover{background:var(--panel);color:var(--limon)}
main{padding:20px 24px;min-width:0;max-width:60rem}
h1{font-size:22px;margin:0 0 8px}
.giris{margin:0 0 20px}.giris p{margin:4px 0}.durum{font-size:15px}.durum a{display:inline-block;padding:10px 0}
h2{font-size:15px;margin:32px 0 10px;color:var(--limon)}
h3{font-size:15px;margin:18px 0 8px;color:var(--soluk);font-family:var(--mono)}
h4{font-size:14px;margin:10px 0 4px;color:var(--soluk)}
.soluk,small{color:var(--soluk)}
p{margin:6px 0}
.ozet-cumle{font-size:15px;background:var(--panel);border:1px solid var(--cizgi);border-left:3px solid var(--limon);border-radius:6px;padding:10px 14px;margin:0 0 8px}
.ileti,.uyari{background:var(--panel-2);border:1px solid var(--cizgi);border-radius:6px;padding:8px 12px;margin:0 0 12px}
.ileti{border-color:var(--mavi)}.uyari{border-color:var(--limon);color:var(--limon)}
.kart{background:var(--panel);border:1px solid var(--cizgi);border-radius:6px;padding:12px 14px;margin:0 0 10px}
.kart-ust{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center}
.kart-ust strong{font-size:15px;overflow-wrap:anywhere}
.rozet{display:inline-block;font-family:var(--mono);font-size:13px;padding:1px 8px;border-radius:10px;border:1px solid var(--cizgi);color:var(--soluk)}
.rozet.dikkat{color:var(--limon);border-color:var(--limon)}
.rozet.iyi{color:var(--yesil);border-color:var(--yesil)}
.rozet.kotu{color:var(--kirmizi);border-color:var(--kirmizi)}
.degisim{display:grid;gap:6px;margin:4px 0 8px}
.degisim>div{border-radius:4px;padding:6px 10px;border-left:3px solid var(--cizgi)}
.once{background:rgba(255,180,171,.08);border-left-color:var(--kirmizi)!important}
.sonra{background:rgba(103,223,112,.08);border-left-color:var(--yesil)!important}
.et{display:block;font-size:13px;color:var(--soluk);text-transform:uppercase;letter-spacing:.04em}
.m{white-space:pre-wrap;overflow-wrap:anywhere}
.satir .once .m{text-decoration:line-through;color:var(--kirmizi)}
.once.uzun .m,.satir .once.uzun .m{text-decoration:none}.once.uzun del{text-decoration:none}
.satir .sonra .m{color:var(--yesil)}
del{background:rgba(255,180,171,.22);color:var(--kirmizi);text-decoration:line-through}
ins{background:rgba(103,223,112,.22);color:var(--yesil);text-decoration:none}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--zemin);border:1px solid var(--cizgi);border-radius:6px;padding:10px;font:12px/1.5 var(--mono);margin:6px 0}
details{margin:8px 0}summary{cursor:pointer;color:var(--soluk);display:list-item;padding:10px 0;min-height:44px}summary:hover{color:var(--limon)}
.kart form{margin:4px 0 0}
.kapsam{border:0;padding:0;margin:8px 0}.kapsam legend{color:var(--soluk);padding:0 0 2px}
.secenek{display:flex;align-items:center;gap:10px;min-height:44px;cursor:pointer}.secenek input{width:22px;height:22px;margin:0;accent-color:var(--limon)}
.ret{border-top:1px solid var(--cizgi);margin-top:10px}.ret label{display:block;margin:4px 0}.ret form{margin-top:0}.ret p{margin:4px 0 10px}
.tam summary{color:var(--mavi)}
.kabuk.tek{display:block;max-width:60rem}
.govde-tam{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--panel);border:1px solid var(--cizgi);border-radius:6px;padding:12px 14px;margin:10px 0}
.yol{overflow-wrap:anywhere;font:13px/1.5 var(--mono);color:var(--soluk)}
.oneri-metin{white-space:pre-wrap;overflow-wrap:anywhere;margin:6px 0}
.liste{list-style:none;padding:0;margin:0;display:grid;gap:6px}
.liste li{background:var(--panel);border:1px solid var(--cizgi);border-radius:6px;padding:8px 12px}
.liste li.secili{background:var(--panel-2);border-color:var(--limon);box-shadow:inset 3px 0 0 var(--limon)}
.liste li span.cumle{display:block;color:var(--soluk);font-size:13px}
.liste a{display:inline-block;padding:10px 0}
.klasorsuz li{margin:4px 0}
.dokunma ul{margin:4px 0 8px;padding-left:18px}
.dokunma li{margin:2px 0}
@media(max-width:760px){.kabuk{grid-template-columns:1fr}.yan{position:static;height:auto;border-right:0;border-bottom:1px solid var(--cizgi)}.yan nav{flex-direction:row;flex-wrap:wrap}.yan-alt{display:none}.sayfa-alt{display:block}main{padding:14px}}
"""

def _form(yol,alanlar,dugme,kapali,ek='',sinif=''):
    gizli=''.join(f'<input type="hidden" name="{ESC(a)}" value="{ESC(b)}">' for a,b in alanlar.items())
    return f'<form method="post" action="{yol}">{gizli}{ek}<button type="submit"{' class="'+sinif+'"' if sinif else ''}{" disabled" if kapali else ""}>{ESC(dugme)}</button></form>'

KARAR_AD=dict(kisalt='Düzeltme',arsiv='Arşiv',dokunma='Dokunma')
DURUM_AD=dict(atlandi='Atlandı',hata='Hata',kota='Kota',private='Gizli',geri_alindi='Geri alındı',durduruldu='Durduruldu')
DURUM_SINIF=dict(hata='kotu',kota='kotu')

def _ad(tablo,v):return tablo.get(v,v) if isinstance(v,str) else v

def _etiket(g):
    """Gecenin okunur adı: yerel tarih ve saat; zaman okunamazsa koşu kimliği."""
    z=g.get('zaman')
    try:return time.strftime('%d.%m.%Y %H:%M',time.localtime(z))
    except (TypeError,ValueError,OverflowError,OSError):return str(g.get('kosu'))

def _gruplar(gruplar,ic,etiket='h3'):
    """{ad: [parça]} -> başlıklı gruplar; 'Genel' önce, ötekiler ada göre."""
    return ''.join(f'<section><{etiket}>{ESC(ad)}</{etiket}>{ic(gruplar[ad])}</section>' for ad in sorted(gruplar,key=lambda a:(a!='Genel',a.casefold())))

INTRO='Bekçi her gece notlarını gözden geçirir ve gereken değişiklikleri kendisi yapar. Onay vermen gerekmez, istemediğin değişiklikleri geri alabilirsin. Yeni öneriler sen kabul edene kadar hafızaya eklenmez.'
ALT_METIN='Panel 30 dakika işlem yapılmazsa kapanır. Gece bakımı devam eder.'

def _oneri_karti(r,donuk,gece):
    oid=r['id'];baslik=(r.get('title') or '').strip()
    gizli=f'<input type="hidden" name="oneri" value="{ESC(oid)}">'+(f'<input type="hidden" name="gece" value="{ESC(gece)}">' if gece else '')
    kapali=' disabled' if donuk else ''
    s=[f'<div class="kart"><div class="kart-ust"><strong>{ESC(baslik or "(başlıksız)")}</strong><span class="rozet">{ESC(_proje_adi(r.get("proje")))}</span></div>'
       f'<div class="oneri-metin">{ESC(r.get("text",""))}</div><p class="soluk">Neden: {ESC(r.get("reason",""))}</p>']
    if not baslik:s.append('<p class="soluk">Başlıksız eski öneri yalnızca reddedilebilir.</p>')
    else:
        proje=r.get('proje')
        secenek=lambda deger,metin,sec:f'<label class="secenek"><input type="radio" name="kapsam" value="{deger}"{" checked" if sec else ""}> <span>{metin}</span></label>'
        if proje:
            ikili=secenek('proje',f'Yalnızca {ESC(_proje_adi(proje))} projesinde',True)+secenek('genel','Tüm projelerde',False)
            not_=''
        else:
            ikili=secenek('genel','Tüm projelerde',True)
            not_='<p class="soluk">Proje belirtilmemiş. Bu öneriyi yalnızca tüm projeler için kaydedebilirsin.</p>'
        s.append(f'<form method="post" action="/kabul">{gizli}<fieldset class="kapsam"><legend>Nerede hatırlansın?</legend>{ikili}</fieldset>{not_}<button type="submit" class="ana"{kapali}>Hafızaya ekle</button></form>')
    rid=f'ret-{ESC(oid)}'
    s.append(f'<details class="ret"><summary>Reddet</summary><form method="post" action="/ret">{gizli}<label for="{rid}">Neden reddediyorsun? (zorunlu)</label>'
             f'<input type="text" id="{rid}" name="gerekce" required><p class="soluk">Öneri hafızaya eklenmez, gerekçen kaydedilir.</p><button type="submit" class="ikincil"{kapali}>Öneriyi reddet</button></form></details></div>')
    return ''.join(s)

def _sayfa(root,secili,ileti):
    root=Path(root)
    donuk=kes.donuk(root)
    liste=geceler(root)
    kosular=[g['kosu'] for g in liste]
    if secili not in kosular:secili=kosular[0] if kosular else None
    bek=havuz.bekleyenler(root)
    ks=havuz.klasorsuz(root)
    n=len(bek)
    s=[f'<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Bekçi · Gece bakımı</title><style>{CSS}</style></head><body><div class="kabuk">'
       '<aside class="yan"><div class="marka"><strong>Bekçi</strong><small>Gece bakımı</small></div><nav>'
       f'<a href="#oneriler">Bekleyen öneriler ({n})</a><a href="#son-gece">Gece bakımı</a><a href="#onceki">Son 7 gece</a><a href="#klasorsuz">Klasörü bulunamayan projeler ({len(ks)})</a>'
       f'</nav><p class="yan-alt">{ESC(ALT_METIN)}</p></aside><main>'
       f'<header class="giris"><h1>Bekçi · Gece bakımı</h1><p>{ESC(INTRO)}</p>'
       +(f'<p class="durum"><strong>{n} öneri kararını bekliyor</strong> · <a href="#oneriler">Önerilere bak</a></p>' if n else '<p class="durum">Kararını bekleyen öneri yok.</p>')+'</header>']
    if donuk:s.append(f'<p class="uyari">{ESC(kes.DONDURMA_METNI)}</p>')
    s.append('<section id="oneriler">')
    if ileti:s.append(f'<p class="ileti" role="status">{ESC(ileti)}</p>')
    s.append(f'<h2>Bekleyen öneriler ({n})</h2>')
    if not bek:s.append('<p class="soluk">Bekleyen öneri yok.</p>')
    for r in bek:s.append(_oneri_karti(r,donuk,secili))
    s.append('</section><section id="son-gece">')
    if secili:
        g=next(g for g in liste if g['kosu']==secili)
        s.append(_degisiklikler(root,secili,donuk,_etiket(g),_cumle(g),secili!=kosular[0]))
    else:s.append('<h2>Gece bakımı</h2><p class="soluk">Henüz gece bakımı yapılmadı.</p>')
    s.append('</section><section id="onceki"><h2>Son 7 gece</h2><ul class="liste">')
    for g in liste:
        ad=' class="secili"' if g['kosu']==secili else ''
        isaret=' <span class="rozet dikkat">Görüntülenen gece</span>' if g['kosu']==secili else ''
        s.append(f'<li{ad}><a href="/?gece={quote(str(g["kosu"]))}">{ESC(_etiket(g))}</a>{isaret}<span class="cumle">{ESC(_cumle(g))}</span></li>')
    s.append(f'</ul></section><section id="klasorsuz"><h2>Klasörü bulunamayan projeler ({len(ks)})</h2>')
    if not ks:s.append('<p class="soluk">Yok.</p>')
    else:
        s.append('<p class="soluk">Bu projelerin klasörleri bulunamadı. Notlar hafızada duruyor.</p><ul class="klasorsuz">'
                 +''.join(f'<li><strong>{ESC(Path(y).name or y)}</strong> <small>{n} not</small><details><summary>Konumu göster</summary><p class="yol">{ESC(y)}</p></details></li>' for y,n in sorted(ks.items()))+'</ul>')
    s.append(f'</section></main></div><footer class="sayfa-alt">{ESC(ALT_METIN)}</footer></body></html>')
    return '\n'.join(s)

GERI_METIN=dict(kisalt='Notun önceki hâline dön',arsiv='Arşivden çıkar')
BAYAT='Bu not daha sonra değişti. Yeni değişiklikleri korumak için geri alınamıyor.'

def _basarisiz_rozet(karar,durum):
    """Uygulanmamış satırın rozeti; yapılmamış işi yapılmış gibi göstermez."""
    if not isinstance(durum,str):return None
    ek={'kota':'Düzeltilemedi — kullanım sınırı doldu','hata':'Düzeltilemedi — hata'}
    if karar=='arsiv':ek={'kota':'Arşivlenemedi — kullanım sınırı doldu','hata':'Arşivlenemedi — hata'}
    if durum in ek:return ('kotu',ek[durum])
    if durum=='atlandi':return ('','Atlandı')
    if durum=='private':return ('','Okunmadı — gizli bilgi')
    return None

def _degisiklikler(root,kosu,donuk,etiket=None,cumle='',eski_gece=False):
    satirlar=[r for r in gece_kayit.satirlar(root) if isinstance(r,dict) and r.get('tur')!='ozet']
    geri={x['ref'] for x in satirlar if x.get('durum')=='geri_alindi' and isinstance(x.get('ref'),str) and x['ref']}
    s=['<h2>Gece bakımı</h2>']
    if eski_gece:s.append('<p class="soluk">Eski bir geceyi görüntülüyorsun; bekleyen öneriler her zaman günceldir. <a href="/">Son geceye dön</a></p>')
    if cumle:s.append(f'<p class="ozet-cumle">{ESC(etiket)} — {ESC(cumle)}</p>')
    dokunma={}
    kartlar={}
    onbellek={}
    for r in satirlar:
        if r.get('kosu')!=kosu:continue
        n=_not(root,r.get('kimlik',''))
        grup=_proje_adi(n.proje,n.kapsam) if n else 'Genel'
        baslik=n.baslik if n else r.get('kimlik','')
        if r.get('karar')=='dokunma':
            dokunma.setdefault(grup,[]).append(f'<li>{ESC(baslik)} <small>{ESC(r.get("gerekce",""))}</small></li>');continue
        if r.get('karar') not in ('kisalt','arsiv'):continue
        durum=r.get('durum')
        icerik=''
        if r.get('id') in geri:rozet=[('','Geri alındı')]
        else:
            rozet=[]
            if r.get('karar')=='kisalt' and r.get('eski_dosya'):rozet,icerik=_duzeltme(root,r)
            if r.get('karar')=='arsiv' and r.get('eski_dosya'):icerik=_arsiv_notu(root,r)
            if durum=='uygulandi':
                if r.get('karar')=='arsiv':rozet=[('dikkat','Arşivlendi')]
                elif not rozet:rozet=[('dikkat','Düzeltildi')]
            else:
                b=_basarisiz_rozet(r.get('karar'),durum)
                if b:rozet=[b]
                else:rozet=[(DURUM_SINIF.get(durum,'') if isinstance(durum,str) else '',str(_ad(DURUM_AD,durum)) if durum else 'Bilinmiyor')];rozet.insert(0,('',str(_ad(KARAR_AD,r.get('karar')))))
            if _geri_alinabilir(r):
                if _geri_taze_mi(root,r):icerik+=_form('/geri',dict(kayit=r['id'],gece=kosu),GERI_METIN[r['karar']],donuk,sinif='ikincil')
                else:
                    for eski_ileti in ('Not sonradan değişti.','Not arşivde değil.','Fark okunamadı.','Not okunamadı.','Eski metin okunamadı.'):
                        icerik=icerik.replace(f'<p class="soluk">{eski_ileti}</p>','')
                    icerik+=f'<p class="soluk">{ESC(BAYAT)}</p>'
        kaynak=_kaynak_satiri(n,onbellek,r.get('id') if isinstance(r.get('id'),str) and r['id'] else None,kosu) if n else ''
        rz=''.join(f'<span class="rozet {ESC(c)}">{ESC(m)}</span>' for c,m in rozet)
        kid=f' id="kart-{ESC(r["id"])}"' if isinstance(r.get('id'),str) and r['id'] else ''
        kartlar.setdefault(grup,[]).append(f'<div class="kart"{kid}><div class="kart-ust"><strong>{ESC(baslik)}</strong>{rz}</div>{kaynak}<p class="soluk">Neden: {ESC(r.get("gerekce",""))}</p>{icerik}</div>')
    if kartlar:s.append(_gruplar(kartlar,''.join))
    else:s.append('<p class="soluk">Bu gece düzeltme ya da arşiv yok.</p>')
    if dokunma:
        sayi=sum(len(v) for v in dokunma.values())
        s.append(f'<details class="dokunma"><summary>Dokunulmayan notlar ({sayi})</summary>{_gruplar(dokunma,lambda l:"<ul>"+"".join(l)+"</ul>","h4")}</details>')
    return '\n'.join(s)

# --- tam not sayfası ---
GIZLI_NOT='Bu not gizli bilgi içerdiği için panelde gösterilmiyor.'

def _kabuk(baslik,ic):
    return (f'<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{ESC(baslik)}</title>'
            f'<style>{CSS}</style></head><body><div class="kabuk tek"><main>{ic}</main></div></body></html>')

def _gizli_mi(root,r,n):
    """Satır özel diye işaretliyse, ön bilgi gizli diyorsa ya da metinde sır varsa (kapalı başarısız) True."""
    if r.get('durum')=='private':return True
    try:
        ob,_,celiski=ae.normalize_privacy_metadata(n.on_bilgi)
        if celiski or ob.get('visibility')=='private':return True
        return redact(n.yol.read_text(encoding='utf-8'),Path(root)/'state')[1]>0
    except Exception:return True

def _not_sayfasi(root,kayit,gece):
    """(durum kodu, sayfa). Satır yalnız karar defterinden id ile bulunur; yol sorgudan alınmaz."""
    bulunamadi=(404,_kabuk('Not bulunamadı',f'<h1>Not bulunamadı.</h1><p><a href="/">Panele dön</a></p>'))
    if not isinstance(kayit,str) or not kayit:return bulunamadi
    r=next((x for x in gece_kayit.satirlar(root) if isinstance(x,dict) and x.get('tur')!='ozet'
            and x.get('id')==kayit and x.get('durum')!='geri_alindi' and x.get('karar') in ('kisalt','arsiv') and isinstance(x.get('kimlik'),str)),None)
    n=_not(root,r['kimlik']) if r else None
    if not n:return bulunamadi
    gecerli=isinstance(gece,str) and any(g['kosu']==gece for g in geceler(root))
    geri=('/?gece='+quote(gece,safe='') if gecerli else '/')+'#kart-'+quote(kayit,safe='')
    donus=f'<p><a href="{ESC(geri)}">Panele dön</a></p>'
    if _gizli_mi(root,r,n):return 200,_kabuk('Not',f'<h1>Not</h1><p class="soluk">{ESC(GIZLI_NOT)}</p>{donus}')
    ic=[f'<h1>{ESC(n.baslik)}</h1>',_kaynak_satiri(n,{})]
    if n.ozet and n.ozet.strip():ic.append(f'<p class="ozet-cumle">{ESC(n.ozet)}</p>')
    ic.append(f'<div class="govde-tam">{ESC(n.govde)}</div>')
    return 200,_kabuk(n.baslik,''.join(ic)+donus)

# --- yazan işlemler ---
def _yaz(root,islem):
    """write.lock -> commit.lock altında çalıştırır; sahibe gösterilecek iletiyi döndürür."""
    root=Path(root)
    if kes.donuk(root):return kes.DONDURMA_METNI
    try:
        with (root/'write.lock').open('a') as l1:
            try:fcntl.flock(l1,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return MESGUL
            with (root/'commit.lock').open('a') as l2:
                fcntl.flock(l2,fcntl.LOCK_EX)
                if kes.donuk(root):return kes.DONDURMA_METNI
                return islem()
    except (gece.GeriHatasi,havuz.HavuzHatasi) as e:return str(e)
    except Exception:return 'İşlem yapılamadı.'

def _kimliksiz(ileti):
    """İletideki kayıt kimliği benzeri onaltılık dizgileri (8+ hane) atar."""
    return re.sub(r'\s*\b[0-9a-f]{8,}\b','',ileti)

class Isleyici(BaseHTTPRequestHandler):
    timeout=10
    server_version='Panel'
    def log_message(self,*a,**k):pass

    def _gonder(self,kod,govde=b'',tur='text/html; charset=utf-8',ek=()):
        self.send_response(kod)
        self.send_header('Content-Type',tur)
        self.send_header('Content-Length',str(len(govde)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','same-origin')  # no-referrer: Chromium form POST'ta Origin: null yollar, Origin denetimi hepsini reddeder
        self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
        for a,b in ek:self.send_header(a,b)
        self.end_headers()
        if govde:self.wfile.write(govde)
    def _red(self,kod=403,metin='Erişim yok.'):
        self._gonder(kod,metin.encode(),'text/plain; charset=utf-8')
    def _yonlendir(self,yer,ek=()):
        self._gonder(303,b'',ek=(('Location',yer),)+tuple(ek))
    def _cerez_dogru(self):
        try:c=SimpleCookie(self.headers.get('Cookie',''))
        except Exception:return False
        m=c.get('oturum')
        jeton=self.server.jeton
        return bool(m and jeton and secrets.compare_digest(m.value.encode(),jeton.encode()))

    def do_GET(self):
        u=urlsplit(self.path)
        q=parse_qs(u.query)
        if u.path=='/not':
            if not self._cerez_dogru():return self._red()
            self.server.son=self.server.saat()
            kod,sayfa=_not_sayfasi(self.server.root,q.get('kayit',[None])[0],q.get('gece',[None])[0])
            return self._gonder(kod,sayfa.encode())
        if u.path!='/':
            if not self._cerez_dogru():return self._red()
            self.server.son=self.server.saat()
            return self._red(404,'Yok.')
        if 'k' in q:
            a=self.server.anahtar
            if a is not None and secrets.compare_digest(q['k'][0].encode(),a.encode()):
                self.server.anahtar=None
                self.server.son=self.server.saat()
                self.server.jeton=secrets.token_urlsafe(32)
                return self._yonlendir('/',[('Set-Cookie',f'oturum={self.server.jeton}; HttpOnly; SameSite=Strict; Path=/')])
            return self._red()
        if not self._cerez_dogru():return self._red()
        self.server.son=self.server.saat()
        sayfa=_sayfa(self.server.root,q.get('gece',[None])[0],q.get('ileti',[''])[0])
        self._gonder(200,sayfa.encode())

    def do_POST(self):
        if not self._cerez_dogru():return self._red()
        self.server.son=self.server.saat()
        port=self.server.server_address[1]
        if self.headers.get('Host')!=f'127.0.0.1:{port}' or self.headers.get('Origin')!=f'http://127.0.0.1:{port}':return self._red()
        try:n=int(self.headers.get('Content-Length') or 0)
        except ValueError:return self._red(400,'Geçersiz istek.')
        if n<0:return self._red(400,'Geçersiz istek.')
        if n>GOVDE_SINIR:return self._red(413,'Çok büyük.')
        f={k:v[0] for k,v in parse_qs(self.rfile.read(n).decode('utf-8','replace'),keep_blank_values=True).items()}
        root=self.server.root
        yol=urlsplit(self.path).path
        if yol=='/geri':
            def islem():
                satir=gece.geri_al(root,f.get('kayit',''))
                return 'Not arşivden çıkarıldı.' if satir.get('karar')=='arsiv' else 'Not önceki hâline döndü.'
        elif yol=='/kabul':
            def islem():
                oid,kapsam=f.get('oneri',''),f.get('kapsam','')
                satir=next((r for r in havuz.satirlar(root) if r.get('id')==oid),None)
                havuz.kabul(root,oid,kapsam)
                if kapsam=='proje':return f'Öneri yalnızca {_proje_adi(satir.get("proje") if satir else None)} projesi için hafızaya eklendi.'
                return 'Öneri tüm projeler için hafızaya eklendi.'
        elif yol=='/ret':
            def islem():
                havuz.ret(root,f.get('oneri',''),f.get('gerekce',''));return 'Öneri reddedildi.'
        else:return self._red(404,'Yok.')
        ileti=_kimliksiz(_yaz(root,islem))
        kosu=f.get('gece','')
        yer='/?'
        if kosu and any(g['kosu']==kosu for g in geceler(root)):yer+='gece='+quote(kosu)+'&'
        yer+='ileti='+quote(ileti)
        yer+='#kart-'+quote(f.get('kayit',''),safe='') if yol=='/geri' and f.get('kayit') else '#oneriler'
        self._yonlendir(yer)

class Panel(HTTPServer):
    timeout=0.5
    def __init__(self,root,port,anahtar,*,saat=time.monotonic):
        super().__init__(('127.0.0.1',port),Isleyici)
        self.root=Path(root);self.anahtar=anahtar;self.jeton=None
        self.saat=saat;self.son=saat()
    def calis(self,bosta=BOSTA_SN):
        self.son=self.saat()
        while self.saat()-self.son<bosta:
            self.handle_request()

# --- başlatma ---
def calistir(args,sessiz=False):subprocess.run(args,check=True,stderr=subprocess.DEVNULL if sessiz else None)
def ac(url):subprocess.run(['xdg-open',url],check=False)
def durdur(systemd_run):
    try:systemd_run(['systemctl','--user','stop',BIRIM],sessiz=True)
    except Exception:pass

def baslat(root,*,systemd_run,ac,bekle=5.0):
    root=Path(root)
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    anahtar=secrets.token_urlsafe(32)
    d=root/'state/panel'
    d.mkdir(mode=0o700,parents=True,exist_ok=True)
    yol=d/'baslat.json'
    fd=os.open(yol,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f:
        os.fchmod(f.fileno(),0o600);json.dump(dict(port=port,anahtar=anahtar),f)
    try:
        durdur(systemd_run)
        systemd_run(['systemd-run','--user','--unit=avenox-panel','--collect','--quiet','/usr/bin/python3','-I','-B',str(Path(__file__).resolve()),'sun',str(root)])
        bitis=time.monotonic()+bekle
        while True:
            try:
                socket.create_connection(('127.0.0.1',port),timeout=0.2).close();break
            except OSError:
                if time.monotonic()>=bitis:raise RuntimeError('Panel açılmadı.') from None
                time.sleep(0.05)
    except BaseException:
        yol.unlink(missing_ok=True);raise
    ac(f'http://127.0.0.1:{port}/?k={anahtar}')

def sun(root):
    yol=Path(root)/'state/panel/baslat.json'
    b=json.loads(yol.read_text())
    yol.unlink()
    p=Panel(root,b['port'],b['anahtar'])
    try:p.calis()
    finally:p.server_close()

if __name__=='__main__':
    a=sys.argv[1:]
    if a==['--dene']:sys.exit(0)
    if len(a)==2 and a[0]=='sun':
        os.umask(0o077);sun(a[1]);sys.exit(0)
    print('Kullanım: panel.py sun <kök>',file=sys.stderr);sys.exit(2)
