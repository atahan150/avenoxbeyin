"""Yerel gece paneli: sahibin gecenin kararlarını görüp geri aldığı, önerileri karara bağladığı küçük sayfa."""
import sys, os, json, time, html, hashlib, secrets, socket, fcntl, difflib, subprocess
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

def _baslik(root,kimlik):
    try:return notlar.oku(Path(root)/'vault',kimlik).baslik
    except Exception:return kimlik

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

def _arsiv_notu(root,r):
    """Arşiv kaydı için güncel durum ya da arşivlenen notun eski metni (katlanmış)."""
    try:
        n=notlar.oku(Path(root)/'vault',r['kimlik'])
        arsivde=notlar.arsivde(n)
        simdi=_sha(n.yol.read_bytes())
    except Exception:return '<p>Not okunamadı.</p>'
    if not arsivde:return '<p>Not arşivde değil.</p>'
    if simdi!=r.get('sonuc_sha'):return '<p>Not sonradan değişti.</p>'
    try:
        yol=(Path(root)/r['eski_dosya']).resolve()
        yol.relative_to((Path(root)/'state/gece/eski').resolve())
        eski=yol.read_bytes().decode('utf-8','replace')
    except Exception:return '<p>Eski metin okunamadı.</p>'
    return f'<details><summary>Arşivlenen not</summary><pre>{ESC(eski)}</pre></details>'

def _geri_alinabilir(r):
    return r.get('durum') in ('uygulandi','hata') and r.get('karar') in ('kisalt','arsiv') and r.get('eski_dosya') and r.get('sonuc_sha') and r.get('id')

# --- sayfa ---
CSS="""body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:1rem auto;padding:0 1rem;color:#222;background:#fafafa}
h1{font-size:1.4rem}h2{font-size:1.15rem;margin-top:2rem;border-bottom:1px solid #ccc}
.kart,.oneri{background:#fff;border:1px solid #ccc;border-radius:6px;padding:.6rem .9rem;margin:.7rem 0}
.ileti{background:#e8f3ff;border:1px solid #9bc;padding:.5rem .8rem;border-radius:6px}
.uyari{background:#fff0d6;border:1px solid #d9a441;padding:.5rem .8rem;border-radius:6px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f3f3;padding:.5rem;border-radius:4px}
.gece a{margin-right:.8rem}.secili{font-weight:700}small{color:#555}
button{font:inherit;padding:.25rem .7rem;margin-right:.4rem}input[type=text]{font:inherit;width:60%}"""

def _form(yol,alanlar,dugme,kapali,ek=''):
    gizli=''.join(f'<input type="hidden" name="{ESC(a)}" value="{ESC(b)}">' for a,b in alanlar.items())
    return f'<form method="post" action="{yol}" style="display:inline">{gizli}{ek}<button type="submit"{" disabled" if kapali else ""}>{ESC(dugme)}</button></form>'

KARAR_AD=dict(kisalt='kısaltma',arsiv='arşiv',dokunma='dokunma')
DURUM_AD=dict(uygulandi='uygulandı',atlandi='atlandı',hata='hata',kota='kota',private='gizli',geri_alindi='geri alındı',durduruldu='durduruldu')

def _ad(tablo,v):return tablo.get(v,v) if isinstance(v,str) else v

def _etiket(g):
    """Gecenin okunur adı: yerel tarih ve saat; zaman okunamazsa koşu kimliği."""
    z=g.get('zaman')
    try:return time.strftime('%d.%m.%Y %H:%M',time.localtime(z))
    except (TypeError,ValueError,OverflowError,OSError):return str(g.get('kosu'))

def _sayfa(root,secili,ileti):
    root=Path(root)
    donuk=kes.donuk(root)
    liste=geceler(root)
    kosular=[g['kosu'] for g in liste]
    if secili not in kosular:secili=kosular[0] if kosular else None
    s=[f'<!doctype html><html lang="tr"><head><meta charset="utf-8"><title>Bekçi paneli</title><style>{CSS}</style></head><body><h1>Bekçi paneli</h1>']
    if donuk:s.append(f'<p class="uyari">{ESC(kes.DONDURMA_METNI)}</p>')
    if ileti:s.append(f'<p class="ileti">{ESC(ileti)}</p>')
    s.append('<h2>Son geceler</h2>')
    if not liste:s.append('<p>Henüz gece bakımı yapılmadı.</p>')
    s.append('<ul class="gece">')
    for g in liste:
        sy=g.get('sayilar') if isinstance(g.get('sayilar'),dict) else {}
        ozet=', '.join(f'{ad} {sy.get(k,0)}' for k,ad in (('taranan','taranan'),('dokunma','dokunma'),('kisalt','kısaltma'),('arsiv','arşiv'),('atlanan','atlanan'),('kota','kota'),('hata','hata'),('private','gizli')))
        if g.get('yarida'):ozet+=', yarıda kaldı'
        elif sy.get('durduruldu'):ozet+=', durduruldu'
        ad='secili' if g['kosu']==secili else ''
        s.append(f'<li class="{ad}"><a href="/?gece={quote(str(g["kosu"]))}">{ESC(_etiket(g))}</a> <small>{ESC(ozet)}</small></li>')
    s.append('</ul>')
    if secili:s.append(_degisiklikler(root,secili,donuk,next(_etiket(g) for g in liste if g['kosu']==secili)))
    s.append('<h2>Bekleyen öneriler</h2>')
    bek=havuz.bekleyenler(root)
    if not bek:s.append('<p>Bekleyen öneri yok.</p>')
    for r in bek:
        proje=r.get('proje') or 'proje bilinmiyor'
        ek='<input type="text" name="gerekce" placeholder="Ret gerekçesi" aria-label="Ret gerekçesi"> '
        s.append(f'<div class="oneri"><strong>{ESC(r.get("title") or "(başlıksız)")}</strong> <small>{ESC(proje)}</small>'
                 f'<pre>{ESC(r.get("text",""))}</pre><p><small>Gerekçe: {ESC(r.get("reason",""))}</small></p>'
                 +_form('/kabul',dict(oneri=r['id'],kapsam='proje'),'Kabul proje',donuk)
                 +_form('/kabul',dict(oneri=r['id'],kapsam='genel'),'Kabul genel',donuk)
                 +_form('/ret',dict(oneri=r['id']),'Ret',donuk,ek)+'</div>')
    s.append('<h2>Klasörü olmayan notlar</h2>')
    ks=havuz.klasorsuz(root)
    if not ks:s.append('<p>Yok.</p>')
    else:s.append('<ul>'+''.join(f'<li>{ESC(y)} <small>{n} not</small></li>' for y,n in sorted(ks.items()))+'</ul>')
    s.append('</body></html>')
    return '\n'.join(s)

def _degisiklikler(root,kosu,donuk,etiket=None):
    satirlar=[r for r in gece_kayit.satirlar(root) if isinstance(r,dict) and r.get('tur')!='ozet']
    geri={x['ref'] for x in satirlar if x.get('durum')=='geri_alindi' and isinstance(x.get('ref'),str) and x['ref']}
    s=[f'<h2>Gece {ESC(kosu if etiket is None else etiket)}</h2>']
    dokunma=[]
    kartlar=0
    for r in satirlar:
        if r.get('kosu')!=kosu:continue
        if r.get('karar')=='dokunma':dokunma.append(r);continue
        if r.get('karar') not in ('kisalt','arsiv'):continue
        kartlar+=1
        baslik=_baslik(root,r.get('kimlik',''))
        govde=[f'<div class="kart"><strong>{ESC(baslik)}</strong> <small>{ESC(_ad(KARAR_AD,r.get("karar")))} · {ESC(_ad(DURUM_AD,r.get("durum")))} · {ESC(r.get("id"))}</small>',
               f'<p>Gerekçe: {ESC(r.get("gerekce",""))}</p>']
        if r.get('id') in geri:govde.append('<p>Geri alındı.</p>')
        else:
            if r.get('karar')=='kisalt' and r.get('eski_dosya'):
                metin,_=_fark(root,r)
                govde.append(f'<pre>{ESC(metin)}</pre>')
            if r.get('karar')=='arsiv' and r.get('eski_dosya'):govde.append(_arsiv_notu(root,r))
            if _geri_alinabilir(r):govde.append(_form('/geri',dict(kayit=r['id'],gece=kosu),'Geri al',donuk))
        govde.append('</div>')
        s.append(''.join(govde))
    if not kartlar:s.append('<p>Bu gece kısaltma ya da arşiv yok.</p>')
    if dokunma:
        s.append(f'<details><summary>Dokunulmayanlar ({len(dokunma)})</summary><ul>'
                 +''.join(f'<li>{ESC(_baslik(root,r.get("kimlik","")))} <small>{ESC(r.get("gerekce",""))}</small></li>' for r in dokunma)+'</ul></details>')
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
def calistir(args):subprocess.run(args,check=True)
def ac(url):subprocess.run(['xdg-open',url],check=False)
def durdur(systemd_run):
    try:systemd_run(['systemctl','--user','stop',BIRIM])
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
