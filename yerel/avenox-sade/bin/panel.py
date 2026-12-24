"""Yerel gece paneli: sahibin gecenin kararlarını görüp geri aldığı, önerileri karara bağladığı küçük sayfa."""
import sys, os, re, json, time, html, hashlib, secrets, socket, fcntl, difflib, subprocess
from http.cookies import SimpleCookie
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote
sys.path.insert(0,str(Path(__file__).resolve().parent))
import gece_kayit, gece, havuz, kes, notlar

BOSTA_SN=1800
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

# --- okunur metinler ---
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
    """Gecenin tek cümlelik özeti (tarihsiz)."""
    sy=g.get('sayilar') if isinstance(g.get('sayilar'),dict) else {}
    c=lambda k:_sayi(sy.get(k))
    if c('taranan')==0:s='Gözden geçirilen not yok.'
    else:
        p=[f"{_ek(c('dokunma'),'yonelme')} dokunulmadı"]
        if c('kisalt'):p.append(f"{_ek(c('kisalt'),'iyelik')} düzeltildi")
        for k,tur,m in (('arsiv','iyelik','arşivlendi'),('atlanan','iyelik','atlandı'),('kota','bulunma','kota doldu'),('hata','bulunma','hata'),('private','iyelik','gizli olduğu için okunmadı')):
            if c(k):p.append(f'{_ek(c(k),tur)} {m}')
        s=f"{c('taranan')} not gözden geçirildi: {', '.join(p)}."
    if g.get('yarida'):s+=' Koşu yarıda kaldı.'
    elif c('durduruldu'):s+=' Koşu durduruldu.'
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

def _onsonra(once,sonra,sinif):
    """Önce/Sonra blokları; boş taraf gösterilmez."""
    bl=[]
    if once:bl.append(f'<div class="once"><span class="et">Önce</span><div class="m">{once}</div></div>')
    if sonra:bl.append(f'<div class="sonra"><span class="et">Sonra</span><div class="m">{sonra}</div></div>')
    return f'<div class="degisim {sinif}">{"".join(bl)}</div>'

def _alan_blogu(ad,eski,yeni):
    yok='<span class="soluk">(yok)</span>'
    return f'<div class="alan"><h4>{ESC(ad)}</h4>{_onsonra(ESC(eski) if eski else yok,ESC(yeni) if yeni else yok,"satir")}</div>'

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
            bloklar.append(_onsonra(*_kelime_farki(p,q),'govde'))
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
button{background:var(--panel-2);color:var(--metin);border:1px solid var(--cizgi);border-radius:4px;padding:6px 12px;font-weight:600;cursor:pointer}
button:hover{border-color:var(--limon);color:var(--limon)}
button.ana{background:var(--limon);border-color:var(--limon);color:var(--zemin)}
button.ana:hover{background:var(--limon-koyu);border-color:var(--limon-koyu);color:var(--zemin)}
button:disabled{opacity:.5;cursor:not-allowed}
input{background:var(--zemin);border:1px solid var(--cizgi);border-radius:4px;padding:6px 8px}
input:focus,button:focus-visible,summary:focus-visible{outline:2px solid var(--limon);outline-offset:1px}
.kabuk{display:grid;grid-template-columns:200px 1fr;min-height:100vh}
.yan{background:var(--zemin);border-right:1px solid var(--cizgi);padding:16px 12px;display:flex;flex-direction:column;gap:16px;position:sticky;top:0;height:100vh;overflow-y:auto}
.marka strong{font-size:18px;color:var(--limon);display:block}
.marka small{display:block;color:var(--soluk);font-family:var(--mono);font-size:11px}
.yan nav{display:flex;flex-direction:column;gap:2px}
.yan nav a{color:var(--metin);text-decoration:none;padding:7px 10px;border-radius:4px}
.yan nav a:hover{background:var(--panel);color:var(--limon)}
main{padding:20px 24px;min-width:0;max-width:60rem}
h1{font-size:20px;margin:0 0 16px}
h2{font-size:15px;margin:32px 0 10px;color:var(--limon)}
#son-gece>h2{margin-top:0}
h3{font-size:13px;margin:18px 0 8px;color:var(--soluk);font-family:var(--mono)}
h4{font-size:12px;margin:10px 0 4px;color:var(--soluk)}
.soluk,small{color:var(--soluk)}
p{margin:6px 0}
.ozet-cumle{font-size:15px;background:var(--panel);border:1px solid var(--cizgi);border-left:3px solid var(--limon);border-radius:6px;padding:10px 14px;margin:0 0 8px}
.ileti,.uyari{background:var(--panel-2);border:1px solid var(--cizgi);border-radius:6px;padding:8px 12px;margin:0 0 12px}
.ileti{border-color:var(--mavi)}.uyari{border-color:var(--limon);color:var(--limon)}
.kart{background:var(--panel);border:1px solid var(--cizgi);border-radius:6px;padding:12px 14px;margin:0 0 10px}
.kart-ust{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center}
.kart-ust strong{font-size:15px;overflow-wrap:anywhere}
.rozet{display:inline-block;font-family:var(--mono);font-size:11px;padding:1px 8px;border-radius:10px;border:1px solid var(--cizgi);color:var(--soluk)}
.rozet.dikkat{color:var(--limon);border-color:var(--limon)}
.rozet.iyi{color:var(--yesil);border-color:var(--yesil)}
.rozet.kotu{color:var(--kirmizi);border-color:var(--kirmizi)}
.degisim{display:grid;gap:6px;margin:4px 0 8px}
.degisim>div{border-radius:4px;padding:6px 10px;border-left:3px solid var(--cizgi)}
.once{background:rgba(255,180,171,.08);border-left-color:var(--kirmizi)!important}
.sonra{background:rgba(103,223,112,.08);border-left-color:var(--yesil)!important}
.et{display:block;font-size:11px;color:var(--soluk);text-transform:uppercase;letter-spacing:.04em}
.m{white-space:pre-wrap;overflow-wrap:anywhere}
.satir .once .m{text-decoration:line-through;color:var(--kirmizi)}
.satir .sonra .m{color:var(--yesil)}
del{background:rgba(255,180,171,.22);color:var(--kirmizi);text-decoration:line-through}
ins{background:rgba(103,223,112,.22);color:var(--yesil);text-decoration:none}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--zemin);border:1px solid var(--cizgi);border-radius:6px;padding:10px;font:12px/1.5 var(--mono);margin:6px 0}
details{margin:8px 0}summary{cursor:pointer;color:var(--soluk)}summary:hover{color:var(--limon)}
.kart form,.satir-form{display:inline-flex;gap:6px;align-items:center;margin:4px 8px 0 0}
.oneri-metin{white-space:pre-wrap;overflow-wrap:anywhere;margin:6px 0}
.liste{list-style:none;padding:0;margin:0;display:grid;gap:6px}
.liste li{background:var(--panel);border:1px solid var(--cizgi);border-radius:6px;padding:8px 12px}
.liste li.secili{background:var(--panel-2);border-color:var(--limon);box-shadow:inset 3px 0 0 var(--limon)}
.liste li span{display:block;color:var(--soluk);font-size:13px}
.dokunma ul{margin:4px 0 8px;padding-left:18px}
.dokunma li{margin:2px 0}
@media(max-width:760px){.kabuk{grid-template-columns:1fr}.yan{position:static;height:auto;border-right:0;border-bottom:1px solid var(--cizgi)}.yan nav{flex-direction:row;flex-wrap:wrap}main{padding:14px}input[type=text]{width:100%}}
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

def _sayfa(root,secili,ileti):
    root=Path(root)
    donuk=kes.donuk(root)
    liste=geceler(root)
    kosular=[g['kosu'] for g in liste]
    if secili not in kosular:secili=kosular[0] if kosular else None
    bek=havuz.bekleyenler(root)
    ks=havuz.klasorsuz(root)
    s=[f'<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Bekçi paneli</title><style>{CSS}</style></head><body><div class="kabuk">'
       '<aside class="yan"><div class="marka"><strong>Bekçi</strong><small>Gece bakımı</small></div><nav>'
       f'<a href="#son-gece">Son gece</a><a href="#onceki">Önceki geceler</a><a href="#oneriler">Bekleyen öneriler ({len(bek)})</a><a href="#klasorsuz">Klasörsüz notlar ({len(ks)})</a>'
       '</nav></aside><main><h1>Bekçi paneli</h1>']
    if donuk:s.append(f'<p class="uyari">{ESC(kes.DONDURMA_METNI)}</p>')
    if ileti:s.append(f'<p class="ileti">{ESC(ileti)}</p>')
    s.append('<section id="son-gece">')
    if secili:
        g=next(g for g in liste if g['kosu']==secili)
        s.append(_degisiklikler(root,secili,donuk,_etiket(g),_cumle(g)))
    else:s.append('<h2>Son gece</h2><p class="soluk">Henüz gece bakımı yapılmadı.</p>')
    s.append('</section><section id="onceki"><h2>Önceki geceler</h2><ul class="liste">')
    for g in liste:
        ad=' class="secili"' if g['kosu']==secili else ''
        s.append(f'<li{ad}><a href="/?gece={quote(str(g["kosu"]))}">{ESC(_etiket(g))}</a><span>{ESC(_cumle(g))}</span></li>')
    s.append('</ul></section><section id="oneriler"><h2>Bekleyen öneriler</h2>')
    if not bek:s.append('<p class="soluk">Bekleyen öneri yok.</p>')
    for r in bek:
        ek='<input type="text" name="gerekce" placeholder="Ret gerekçesi" aria-label="Ret gerekçesi"> '
        s.append(f'<div class="kart"><div class="kart-ust"><strong>{ESC(r.get("title") or "(başlıksız)")}</strong><span class="rozet">{ESC(_proje_adi(r.get("proje")))}</span></div>'
                 f'<div class="oneri-metin">{ESC(r.get("text",""))}</div><p class="soluk">Neden: {ESC(r.get("reason",""))}</p>'
                 +_form('/kabul',dict(oneri=r['id'],kapsam='proje'),'Kabul (bu proje)',donuk,sinif='ana')
                 +_form('/kabul',dict(oneri=r['id'],kapsam='genel'),'Kabul (genel)',donuk,sinif='ana')
                 +_form('/ret',dict(oneri=r['id']),'Ret',donuk,ek,'ikincil')+'</div>')
    s.append('</section><section id="klasorsuz"><h2>Klasörsüz notlar</h2>')
    if not ks:s.append('<p class="soluk">Yok.</p>')
    else:s.append('<ul>'+''.join(f'<li><span title="{ESC(y)}">{ESC(Path(y).name or y)}</span> <small>{n} not</small></li>' for y,n in sorted(ks.items()))+'</ul>')
    s.append('</section></main></div></body></html>')
    return '\n'.join(s)

def _degisiklikler(root,kosu,donuk,etiket=None,cumle=''):
    satirlar=[r for r in gece_kayit.satirlar(root) if isinstance(r,dict) and r.get('tur')!='ozet']
    geri={x['ref'] for x in satirlar if x.get('durum')=='geri_alindi' and isinstance(x.get('ref'),str) and x['ref']}
    s=[f'<h2>Gece {ESC(kosu if etiket is None else etiket)}</h2>']
    if cumle:s.append(f'<p class="ozet-cumle">{ESC(etiket)} — {ESC(cumle)}</p>')
    dokunma={}
    kartlar={}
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
            else:rozet=[(DURUM_SINIF.get(durum,'') if isinstance(durum,str) else '',str(_ad(DURUM_AD,durum)) if durum else 'Bilinmiyor')]
            if _geri_alinabilir(r):icerik+=_form('/geri',dict(kayit=r['id'],gece=kosu),'Geri al',donuk,sinif='ikincil')
            if durum!='uygulandi':rozet.insert(0,('',str(_ad(KARAR_AD,r.get('karar')))))
        rz=''.join(f'<span class="rozet {ESC(c)}">{ESC(m)}</span>' for c,m in rozet)
        kartlar.setdefault(grup,[]).append(f'<div class="kart"><div class="kart-ust"><strong>{ESC(baslik)}</strong>{rz}</div><p class="soluk">Neden: {ESC(r.get("gerekce",""))}</p>{icerik}</div>')
    if kartlar:s.append(_gruplar(kartlar,''.join))
    else:s.append('<p class="soluk">Bu gece düzeltme ya da arşiv yok.</p>')
    if dokunma:
        sayi=sum(len(v) for v in dokunma.values())
        s.append(f'<details class="dokunma"><summary>Dokunulmayan notlar ({sayi})</summary>{_gruplar(dokunma,lambda l:"<ul>"+"".join(l)+"</ul>","h4")}</details>')
    return '\n'.join(s)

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

class Isleyici(BaseHTTPRequestHandler):
    timeout=10
    server_version='Panel'
    def log_message(self,*a,**k):pass

    def _gonder(self,kod,govde=b'',tur='text/html; charset=utf-8',ek=()):
        self.send_response(kod)
        self.send_header('Content-Type',tur)
        self.send_header('Content-Length',str(len(govde)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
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
                gece.geri_al(root,f.get('kayit',''));return 'Geri alındı.'
        elif yol=='/kabul':
            def islem():
                ref=havuz.kabul(root,f.get('oneri',''),f.get('kapsam',''));return f'Kabul edildi: {ref}'
        elif yol=='/ret':
            def islem():
                havuz.ret(root,f.get('oneri',''),f.get('gerekce',''));return 'Reddedildi.'
        else:return self._red(404,'Yok.')
        ileti=_yaz(root,islem)
        kosu=f.get('gece','')
        if yol=='/geri' and kosu and any(g['kosu']==kosu for g in geceler(root)):
            return self._yonlendir('/?gece='+quote(kosu)+'&ileti='+quote(ileti))
        self._yonlendir('/?ileti='+quote(ileti))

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
