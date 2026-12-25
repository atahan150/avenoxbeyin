import sys, io, re, json, socket, shutil, tempfile, threading, unittest, http.client, subprocess, importlib.util
from datetime import datetime
from contextlib import redirect_stdout, redirect_stderr
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote, urlencode, urlsplit, parse_qs
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
from tests.test_yonet import Taban, ob
from tests import test_gece
import notlar, kes, gece, gece_kayit, havuz, panel

def _hafiza():
    l=SourceFileLoader('hafiza_panel_modul',str(BIN/'hafiza'))
    m=importlib.util.module_from_spec(importlib.util.spec_from_loader('hafiza_panel_modul',l));l.exec_module(m);return m
hafiza=_hafiza()
ANAHTAR='anahtar-deneme-degeri'

class PanelTaban(Taban):
    def setUp(self):
        super().setUp()
        self.simdi=datetime.now().astimezone()
        self.srv=panel.Panel(self.root,0,ANAHTAR)
        self.srv.timeout=0.05
        self.port=self.srv.server_address[1]
        self.dur=threading.Event()
        def don():
            while not self.dur.is_set():self.srv.handle_request()
        self.th=threading.Thread(target=don,daemon=True);self.th.start()
        self.addCleanup(self.kapat)
    def gece_notu(self,yol,yukle,govde,**o):
        meta=dict(title='Eski başlık',kapsam='proje',proje=str(self.cwd),yukle=yukle,durum='etkin')
        meta.update(o)
        self.yaz(yol,ob(**{k:v for k,v in meta.items() if v is not None})+govde)
        return notlar.oku(self.v,yol)
    def kapat(self):
        self.dur.set();self.th.join(5);self.srv.server_close()
    def istek(self,yontem,yol,govde=None,cerez=None,origin='ok',host='ok'):
        c=http.client.HTTPConnection('127.0.0.1',self.port,timeout=5)
        h={}
        if cerez:h['Cookie']='oturum='+cerez
        if yontem=='POST':
            h['Content-Type']='application/x-www-form-urlencoded'
            h['Origin']=f'http://127.0.0.1:{self.port}' if origin=='ok' else origin
            if host!='ok':h['Host']=host
            govde=urlencode(govde or {})
        c.request(yontem,yol,body=govde,headers=h)
        r=c.getresponse();b=r.read().decode();hd=dict(r.getheaders());c.close()
        return r.status,hd,b
    def giris(self):
        k,h,_=self.istek('GET','/?k='+ANAHTAR)
        self.assertEqual(k,303)
        return h['Set-Cookie'].split(';')[0].split('=',1)[1]
    def post(self,cerez,yol,**f):
        k,h,_=self.istek('POST',yol,f,cerez)
        self.assertEqual(k,303)
        return unquote(parse_qs(urlsplit(h['Location']).query)['ileti'][0])
    def kisalt_satiri(self,govde='# Eski başlık\n\nBirinci paragraf.\n\nİkinci paragraf.\n',kosu='k1',yeni=None):
        """Gerçek bir kısaltma satırı: eski kopya + diskte yeni metin, motor eşitli."""
        n=self.gece_notu('notes/a.md','arandiginda',govde);self.esitle()
        eski=n.yol.read_bytes()
        yol=gece_kayit.eski_sakla(self.root,eski,self.simdi)
        yeni=yeni or govde.replace('Birinci paragraf.','Kısa.')
        r=notlar.oku(self.v,'notes/a.md')
        n.yol.write_text(r.yol.read_text().replace(govde,yeni),encoding='utf-8');self.esitle()
        sha=gece._sha(n.yol.read_bytes())
        s=gece_kayit.ekle(self.root,dict(kosu=kosu,kimlik='notes/a.md',karar='kisalt',gerekce='tekrar vardı',eski_sha='x',sonuc_sha=sha,eski_dosya=yol,durum='uygulandi'))
        gece_kayit.ekle(self.root,dict(kosu=kosu,tur='ozet',sayilar=dict(taranan=1,kisalt=1,dokunma=0,arsiv=0,atlanan=0,kota=0,hata=0,private=0,durduruldu=0)))
        return n,eski,s
    def etiket(self,z):
        return datetime.fromtimestamp(z).astimezone().strftime('%d.%m.%Y %H:%M')
    def oneri(self,**k):
        r=dict(scope='global',text='Örnek öneri metni',reason='sebep',load='arandiginda',ozet='-',title='Örnek başlık',project='aaaa',proje=str(self.cwd),time=1000)
        r.update(k);r={a:b for a,b in r.items() if b is not None}
        with (self.root/'pool.jsonl').open('a') as f:f.write(json.dumps(r,ensure_ascii=False)+'\n')
        return havuz.kimlik(r)

class Erisim(PanelTaban):
    def test_anahtar_tek_kullanimlik(self):
        k,h,_=self.istek('GET','/?k='+ANAHTAR)
        self.assertEqual((k,h['Location']),(303,'/'))
        self.assertIn('HttpOnly',h['Set-Cookie']);self.assertIn('SameSite=Strict',h['Set-Cookie'])
        self.assertEqual(self.istek('GET','/?k='+ANAHTAR)[0],403)
        self.assertEqual(self.istek('GET','/?k=yanlis')[0],403)
    def test_cerezsiz_403(self):
        self.assertEqual(self.istek('GET','/')[0],403)
        self.assertEqual(self.istek('GET','/?gece=x')[0],403)
        self.assertEqual(self.istek('GET','/','',cerez='uydurma')[0],403)
        c=self.giris()
        self.assertEqual(self.istek('GET','/',cerez=c)[0],200)
        self.assertEqual(self.istek('GET','/',cerez=c+'x')[0],403)
    def test_post_origin_denetimi(self):
        n,eski,s=self.kisalt_satiri();c=self.giris()
        once=n.yol.read_bytes()
        self.assertEqual(self.istek('POST','/geri',dict(kayit=s['id']),c,origin='http://evil.example')[0],403)
        self.assertEqual(self.istek('POST','/geri',dict(kayit=s['id']),c,host='evil.example')[0],403)
        self.assertEqual(self.istek('POST','/geri',dict(kayit=s['id']))[0],403)
        self.assertEqual(n.yol.read_bytes(),once)
    def test_buyuk_govde_413(self):
        c=self.giris()
        self.assertEqual(self.istek('POST','/ret',dict(oneri='a',gerekce='x'*70000),c)[0],413)
    def test_anahtar_gunluge_dusmez(self):
        e,o=io.StringIO(),io.StringIO()
        with redirect_stderr(e),redirect_stdout(o):
            c=self.giris();self.istek('GET','/',cerez=c);self.istek('GET','/?k=yanlis')
        self.assertNotIn(ANAHTAR,e.getvalue()+o.getvalue())
    def test_bosta_kapanir(self):
        t=[0.0]
        def saat():
            t[0]+=0.4;return t[0]
        p=panel.Panel(self.root,0,'x',saat=saat);p.timeout=0.01
        try:p.calis(bosta=1)
        finally:p.server_close()
        self.assertGreater(t[0],1)
    def test_izole_ice_aktarma(self):
        r=subprocess.run([sys.executable,'-I','-B',str(BIN/'panel.py'),'--dene'],capture_output=True,timeout=60)
        self.assertEqual(r.returncode,0,r.stderr)

class Sayfa(PanelTaban):
    def test_not_metni_kacislanir(self):
        kotu='<script>alert(1)</script>'
        n,eski,s=self.kisalt_satiri(govde=f'# {kotu}\n\nBirinci paragraf.\n\nİkinci.\n',yeni=f'# {kotu}\n\nKısa.\n\nİkinci.\n')
        self.oneri(title=kotu,text=kotu)
        c=self.giris()
        _,_,b=self.istek('GET','/',cerez=c)
        self.assertIn('&lt;script&gt;',b);self.assertNotIn('<script>alert',b)
        _,_,b=self.istek('GET','/?ileti='+quote(kotu),cerez=c)
        self.assertNotIn('<script>alert',b)
    def test_kisaltma_farki_gorunur(self):
        self.kisalt_satiri();c=self.giris()
        _,_,b=self.istek('GET','/',cerez=c)
        self.assertIn('tekrar vardı',b);self.assertIn('<del>Birinci paragraf.</del>',b);self.assertIn('<ins>Kısa.</ins>',b);self.assertIn('Notun önceki hâline dön',b)
    def test_sonradan_degisti(self):
        n,_,s=self.kisalt_satiri();n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('Not sonradan değişti.',b);self.assertNotIn('<ins>',b)
    def test_not_yoksa_sayfa_cokmez(self):
        n,_,s=self.kisalt_satiri();n.yol.unlink()
        k,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertEqual(k,200);self.assertIn('notes/a.md',b)
    def test_son_7_gece(self):
        for i in range(9):
            gece_kayit.ekle(self.root,dict(kosu=f'gece{i}',tur='ozet',zaman=1700000000+i*86400,sayilar={}))
        _,_,b=self.istek('GET','/',cerez=self.giris())
        for i in range(2,9):self.assertIn(f'>{self.etiket(1700000000+i*86400)}<',b)
        for i in (0,1):self.assertNotIn(f'>{self.etiket(1700000000+i*86400)}<',b)
    def test_gece_secimi(self):
        self.kisalt_satiri(kosu='k1')
        gece_kayit.ekle(self.root,dict(kosu='k2',tur='ozet',zaman=2**31,sayilar={}))
        c=self.giris()
        self.assertNotIn('Notun önceki hâline dön',self.istek('GET','/',cerez=c)[2])
        self.assertIn('Notun önceki hâline dön',self.istek('GET','/?gece=k1',cerez=c)[2])
    def test_garip_defter_satirlari_cokmez(self):
        n,_,s=self.kisalt_satiri()
        for r in (dict(tur='ozet',zaman=5,sayilar={}),dict(tur='ozet',kosu='g1',zaman=None,sayilar={}),
                  dict(tur='ozet',kosu='g2',zaman='dun',sayilar='x'),dict(tur='ozet',kosu='g3',zaman=7,sayilar=[1]),
                  dict(kosu='k1',kimlik='x',durum='geri_alindi',ref=None),dict(kosu='k1',durum='geri_alindi')):
            gece_kayit.ekle(self.root,r)
        idsiz=dict(kosu='k1',zaman=9,kimlik='notes/a.md',karar='arsiv',durum='uygulandi',eski_dosya='x',sonuc_sha='y',gerekce='g')
        with (self.root/'state/gece/kararlar.jsonl').open('a') as f:f.write(json.dumps(idsiz)+'\n')
        c=self.giris()
        for yol in ('/','/?gece=g2','/?gece=k1'):
            self.assertEqual(self.istek('GET',yol,cerez=c)[0],200,yol)
    def test_klasorsuz_listesi(self):
        self.gece_notu('notes/b.md','arandiginda','# B\n',proje=str(self.tmp/'yok-klasor'))
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('yok-klasor',b)
    def arsiv_satiri(self,kotu='<b>eski</b> metin'):
        n=self.gece_notu('notes/a.md','arandiginda',f'# Eski başlık\n\n{kotu}\n');self.esitle()
        eski=n.yol.read_bytes()
        yol=gece_kayit.eski_sakla(self.root,eski,self.simdi)
        import yonet
        yonet.flip(self.root,'archive',{n.kimlik:gece._sha(eski)})
        sha=gece._sha(n.yol.read_bytes())
        s=gece_kayit.ekle(self.root,dict(kosu='a1',kimlik='notes/a.md',karar='arsiv',gerekce='yinelenen',eski_sha='x',sonuc_sha=sha,eski_dosya=yol,durum='uygulandi'))
        gece_kayit.ekle(self.root,dict(kosu='a1',tur='ozet',sayilar={}))
        return n,s
    def test_arsiv_karti_eski_metni_gosterir(self):
        n,s=self.arsiv_satiri()
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('<details class="eski">',b);self.assertIn('&lt;b&gt;eski&lt;/b&gt; metin',b);self.assertNotIn('<b>eski',b)
        self.assertIn('Arşivden çıkar',b)
    def test_arsiv_karti_arsivde_degil(self):
        import yonet
        n,s=self.arsiv_satiri()
        yonet.flip(self.root,'restore',{n.kimlik:s['sonuc_sha']})
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('Not arşivde değil.',b);self.assertNotIn('eski&lt;/b&gt;',b)
    def test_arsiv_karti_atlanmis_not_yazmaz(self):
        gece_kayit.ekle(self.root,dict(kosu='a1',kimlik='notes/a.md',karar='arsiv',gerekce='g',durum='atlandi'))
        gece_kayit.ekle(self.root,dict(kosu='a1',tur='ozet',sayilar={}))
        k,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertEqual(k,200);self.assertIn('Atlandı',b);self.assertNotIn('Not arşivde değil.',b)
    def test_gece_etiketi_tarih_saat(self):
        z=1798171200
        gece_kayit.ekle(self.root,dict(kosu='ham-kosu-xyz',tur='ozet',zaman=z,sayilar={}))
        e=self.etiket(z)
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn(f'>{e}</a>',b);self.assertIn(f'<p class="ozet-cumle">{e} — ',b)
        self.assertIn('href="/?gece=ham-kosu-xyz"',b)
        self.assertNotIn('>ham-kosu-xyz<',b);self.assertNotIn('Gece ham-kosu-xyz',b);self.assertNotIn('Koşu',b)
    def test_turkce_etiketler(self):
        self.kisalt_satiri()
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Metin kısaldı',b);self.assertNotIn('kısaltma',b);self.assertNotIn('kisalt',b);self.assertNotIn('uygulandi',b);self.assertNotIn('uygulandı',b)
    def test_bilinmeyen_etiket_kacislanir(self):
        gece_kayit.ekle(self.root,dict(kosu='k9',kimlik='notes/a.md',karar='arsiv',gerekce='g',durum='<i>x</i>'))
        gece_kayit.ekle(self.root,dict(kosu='k9',tur='ozet',sayilar={}))
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('&lt;i&gt;x&lt;/i&gt;',b);self.assertNotIn('<i>x',b)
    def test_arsiv_karti_sonradan_degisti(self):
        n,s=self.arsiv_satiri()
        n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('Not sonradan değişti.',b);self.assertNotIn('eski&lt;/b&gt;',b)
    def test_geri_alinmis_kayit(self):
        n,_,s=self.kisalt_satiri();gece.geri_al(self.root,s['id'])
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Geri alındı',b);self.assertNotIn('action="/geri"',b)

class Okunur(PanelTaban):
    def satir(self,govde,donustur,kosu='k1',yol='notes/a.md',**meta):
        """Eski kopyası saklanmış, diskte donustur uygulanmış, motor eşitli düzeltme satırı."""
        n=self.gece_notu(yol,'arandiginda',govde,**meta);self.esitle()
        eski=gece_kayit.eski_sakla(self.root,n.yol.read_bytes(),self.simdi)
        n.yol.write_text(donustur(n.yol.read_text()),encoding='utf-8');self.esitle()
        s=gece_kayit.ekle(self.root,dict(kosu=kosu,kimlik=yol,karar='kisalt',gerekce='deneme sebebi',eski_sha='x',sonuc_sha=gece._sha(n.yol.read_bytes()),eski_dosya=eski,durum='uygulandi'))
        return n,s
    def ozet(self,kosu='k1',**sy):
        gece_kayit.ekle(self.root,dict(kosu=kosu,tur='ozet',zaman=1798171200,sayilar=sy))
    def sayfa(self):
        k,_,b=self.istek('GET','/',cerez=self.giris());self.assertEqual(k,200);return b
    def test_yalniz_baslik_degisti(self):
        n,s=self.satir('# Eski başlık\n\nGövde.\n',lambda m:m.replace('Eski başlık','Yeni başlık',1));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertIn('Başlık düzeltildi',b);self.assertIn('Eski başlık',b);self.assertIn('Yeni başlık',b)
        self.assertNotIn('Metin',b.split('id="onceki"')[0].split('id="son-gece"')[1]);self.assertNotIn('Özet düzeltildi',b)
        gorunen=re.sub(r'<form.*?</form>','',b,flags=re.S)
        gorunen=re.sub(r' id="kart-[^"]*"','',gorunen)  # bağlantı çıpası görünmez
        gorunen=re.sub(r' href="/not\?[^"]*"','',gorunen)  # tam not bağlantısının adresi görünmez
        for yasak in ('@@','"title"',s['id'],'uygulandı'):self.assertNotIn(yasak,gorunen)
    def test_govde_kisaldi(self):
        n,s=self.satir('# Eski başlık\n\nSabit paragraf burada.\n\nBu cümle epey uzundu ve gereksizdi.\n',lambda m:m.replace('Bu cümle epey uzundu ve gereksizdi.','Bu cümle kısa.'));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertIn('Metin kısaldı (−',b);self.assertIn('karakter)',b)
        self.assertIn('<del>epey uzundu ve gereksizdi.</del>',b);self.assertIn('<ins>kısa.</ins>',b)
        self.assertNotIn('Sabit paragraf burada.',b);self.assertIn('… 2 paragraf değişmedi',b)
    def test_ozet_ve_govde_degisti_iki_rozet(self):
        n,s=self.satir('# B\n\nUzun uzun uzun metin.\n',lambda m:m.replace('Uzun uzun uzun metin.','Kısa.'),ozet='eski özet')
        p=n.yol;p.write_text(p.read_text().replace('eski özet','yeni özet'),encoding='utf-8');self.esitle()
        # özet değişince sonuç sha'sı değişir: yeni bir satır yaz
        gece_kayit.ekle(self.root,dict(kosu='k2',kimlik='notes/a.md',karar='kisalt',gerekce='g',eski_sha='x',sonuc_sha=gece._sha(p.read_bytes()),eski_dosya=s['eski_dosya'],durum='uygulandi'))
        b=self.istek('GET','/?gece=k2',cerez=self.giris())[2]
        self.assertIn('Özet düzeltildi',b);self.assertIn('Metin kısaldı',b);self.assertIn('eski özet',b);self.assertIn('yeni özet',b)
    def test_html_her_blokta_kacislanir(self):
        x='<b>x</b>'
        n,s=self.satir(f'# T\n\nbir {x} iki\n',lambda m:m.replace(f'bir {x} iki',f'üç {x} dört').replace('"title": "Eski başlık"',f'"title": "{x} yeni"'),ozet=f'eski {x}')
        p=n.yol;p.write_text(p.read_text().replace(f'eski {x}',f'yeni {x}'),encoding='utf-8');self.esitle()
        gece_kayit.ekle(self.root,dict(kosu='k2',kimlik='notes/a.md',karar='kisalt',gerekce=x,eski_sha='x',sonuc_sha=gece._sha(p.read_bytes()),eski_dosya=s['eski_dosya'],durum='uygulandi'))
        b=self.istek('GET','/?gece=k2',cerez=self.giris())[2]
        self.assertIn('&lt;b&gt;x&lt;/b&gt;',b);self.assertNotIn('<b>',b);self.assertNotIn('x</b>',b)
        self.assertIn('Başlık düzeltildi',b);self.assertIn('Özet düzeltildi',b);self.assertIn('Metin değişti',b)
    def test_eklenen_ve_silinen_kelimede_isaretleme_kacislanir(self):
        eski,yeni='Eski metin burada','Eski <b>yeni</b> metin <script>x</script> burada'
        c=self.giris()
        for ad,(o,y) in dict(ekleme=(eski,yeni),silme=(yeni,eski)).items():
            with self.subTest(ad):
                yol=f'notes/{ad}.md'
                n,s=self.satir(f'# T\n\n{o}\n',lambda m:m.replace(o,y),yol=yol,kosu=ad)
                b=self.istek('GET','/?gece='+ad,cerez=c)[2]
                self.assertNotIn('<b>',b);self.assertNotIn('<script>',b)
                etiket='ins' if ad=='ekleme' else 'del'
                self.assertRegex(b,rf'<{etiket}>[^<]*&lt;b&gt;yeni&lt;/b&gt;')
                self.assertRegex(b,rf'<{etiket}>[^<]*&lt;script&gt;x&lt;/script&gt;')
    def test_baslik_ve_ozet_onsonra_kacislanir(self):
        x='<b>x</b><script>y</script>'
        n,s=self.satir('# T\n\nGövde.\n',lambda m:m.replace('"title": "Eski başlık"',f'"title": "{x}"').replace('eski öz',x),ozet='eski öz')
        b=self.sayfa()
        self.assertNotIn('<b>',b);self.assertNotIn('<script>',b)
        self.assertGreaterEqual(b.count('&lt;b&gt;x&lt;/b&gt;&lt;script&gt;y&lt;/script&gt;'),3)
    def test_bozuk_on_bilgi_eski_dugun_duz_farka_doner(self):
        n,s=self.satir('# T\n\nBirinci.\n',lambda m:m.replace('Birinci.','Kısa.'));self.ozet(kisalt=1,taranan=1)
        yol=self.root/s['eski_dosya']
        yol.write_text('---\n{bozuk json\n---\n# T\n\nBirinci.\n',encoding='utf-8')
        b=self.sayfa()
        self.assertIn('<pre>',b);self.assertIn('-Birinci.',b);self.assertIn('+Kısa.',b);self.assertIn('Notun önceki hâline dön',b)
    def test_proje_gruplari(self):
        self.satir('# A\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'),yol='notes/a.md',proje='/x/zeta-proje')
        self.satir('# B\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'),yol='notes/b.md',proje='/x/alfa-proje')
        self.satir('# C\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'),yol='notes/c.md',kapsam='genel',proje=None)
        self.ozet(kisalt=3,taranan=3)
        b=self.sayfa()
        i=[b.index(f'<h3>{a}</h3>') for a in ('Genel','alfa-proje','zeta-proje')]
        self.assertEqual(i,sorted(i))
        self.assertNotIn('<h3>/x/alfa-proje',b.split('id="onceki"')[0])  # grup başlığı tam yol göstermez (kaynak satırı gösterir)
    def test_dokunulmayanlar_gruplu_ve_katlanmis(self):
        self.gece_notu('notes/d.md','arandiginda','# D\n',title='Dokunulan',proje='/x/alfa-proje')
        gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/d.md',karar='dokunma',gerekce='iyi hâlde',durum='uygulandi'))
        self.ozet(dokunma=1,taranan=1)
        b=self.sayfa()
        self.assertIn('Dokunulmayan notlar (1)',b);self.assertIn('<h4>alfa-proje</h4>',b);self.assertIn('Dokunulan',b)
    def test_gece_cumlesi(self):
        e=self.etiket(1798171200)
        self.ozet(taranan=80,dokunma=64,kisalt=16)
        b=self.sayfa()
        self.assertIn(f"{e} — 80 not gözden geçirildi: 64&#x27;üne dokunulmadı, 16&#x27;sı düzeltildi.",b)
    def test_cumle_duzeltme_sifirsa_yok(self):
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=5,dokunma=5))),"5 not gözden geçirildi: 5'ine dokunulmadı.")
    def test_bozuk_simdiki_on_bilgi_duz_farka_doner(self):
        n,s=self.satir('# T\n\nBirinci.\n',lambda m:m.replace('Birinci.','Kısa.'));self.ozet(kisalt=1,taranan=1)
        n.yol.write_text('---\n{"title": "Sızıntı JSON", bozuk\n---\n# T\n\nKısa.\n',encoding='utf-8')
        gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/a.md',karar='kisalt',gerekce='g',eski_sha='x',sonuc_sha=gece._sha(n.yol.read_bytes()),eski_dosya=s['eski_dosya'],durum='uygulandi'))
        b=self.sayfa()
        self.assertIn('<pre>',b);self.assertNotIn('class="once"',b)
    def test_garip_durum_degerleri_cokmez(self):
        for d in ([1],{'a':1}):
            gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/a.md',karar='kisalt',gerekce='g',durum=d))
        self.ozet()
        self.sayfa()
    def test_govde_siniri_ve_tek_tarafli_blok(self):
        uzun='kelime '*1500
        n,s=self.satir('# T\n\nbaşlangıç.\n',lambda m:m.replace('başlangıç.','başlangıç.\n\n'+uzun))
        self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertIn('(devamı kısaltıldı)',b)
        self.assertGreaterEqual(b.count('kelime'),570)  # 4000 karakterin tamamı eklenen tarafa gider
    def test_crlf_paragraflari(self):
        self.assertEqual(panel._paragraflar('a\r\n\r\nb\r\n \r\nc'),['a','b','c'])
    def test_cumle_ekleri_ve_durumlar(self):
        g=dict(sayilar=dict(taranan=20,dokunma=3,kisalt=1,arsiv=2,atlanan=1,kota=3,hata=1,private=1),yarida=True)
        self.assertEqual(panel._cumle(g),"20 not seçildi, 9'u gözden geçirildi: 3'üne dokunulmadı, 1'i düzeltildi, 2'si arşivlendi, 1'i atlandı, 3'ünde kota doldu, 1'inde hata, 1'i gizli olduğu için okunmadı. Kullanım sınırı dolduğu için bakım yarıda kaldı.")
        g=dict(sayilar=dict(taranan=100,dokunma=80,kisalt=10,durduruldu=1))
        self.assertEqual(panel._cumle(g),"100 not seçildi, 90'ı gözden geçirildi: 80'ine dokunulmadı, 10'u düzeltildi. Bakım durduruldu.")
        self.assertEqual(panel._ek(5,'bulunma'),"5'inde");self.assertEqual(panel._ek(4,'yonelme'),"4'üne");self.assertEqual(panel._ek(9,'iyelik'),"9'u")
    def test_onceki_geceler_ozetli_ve_secili(self):
        self.ozet(kosu='k1',taranan=2,dokunma=2)
        gece_kayit.ekle(self.root,dict(kosu='k0',tur='ozet',zaman=1700000000,sayilar=dict(taranan=1,dokunma=1)))
        b=self.sayfa()
        self.assertIn('<li class="secili"><a href="/?gece=k1">',b);self.assertIn('2 not gözden geçirildi',b)
        self.assertIn('Klasörü bulunamayan projeler (0)',b);self.assertIn('Bekleyen öneriler (0)',b);self.assertIn('Son 7 gece',b)
    def test_oneri_karti_ve_klasorsuz_ipucu(self):
        self.oneri(title='Öneri A',proje='/yol/kisa-ad');self.oneri(title='Öneri B',proje=None,time=2000)
        self.gece_notu('notes/b.md','arandiginda','# B\n',proje='/yok/uzun/klasor-x')
        b=self.sayfa()
        self.assertIn('kisa-ad',b);self.assertNotIn('/yol/kisa-ad',b)
        for d in ('Hafızaya ekle','>Reddet<','Öneriyi reddet'):self.assertIn(d,b)
        self.assertIn('<p class="yol">/yok/uzun/klasor-x</p>',b);self.assertIn('>klasor-x<',b);self.assertIn('Bekleyen öneriler (2)',b)

class PanelV3(PanelTaban):
    satir=Okunur.satir;ozet=Okunur.ozet;sayfa=Okunur.sayfa;arsiv_satiri=Sayfa.arsiv_satiri
    GIRIS='Bekçi her gece notlarını gözden geçirir ve gereken değişiklikleri kendisi yapar. Onay vermen gerekmez, istemediğin değişiklikleri geri alabilirsin. Yeni öneriler sen kabul edene kadar hafızaya eklenmez.'
    def kart_kirp(self,b):
        return b.split('<main>')[1]
    def test_giris_ve_durum_satiri(self):
        c=self.giris();b=self.istek('GET','/',cerez=c)[2]
        self.assertIn('<h1>Bekçi · Gece bakımı</h1>',b);self.assertIn(self.GIRIS,b)
        self.assertIn('Kararını bekleyen öneri yok.',b);self.assertNotIn('Önerilere bak',b)
        self.assertLess(b.index(self.GIRIS),b.index('id="oneriler"'))
        self.oneri(title='A');self.oneri(title='B',time=2000)
        b=self.istek('GET','/',cerez=c)[2]
        self.assertIn('2 öneri kararını bekliyor',b);self.assertIn('<a href="#oneriler">Önerilere bak</a>',b)
        self.assertNotIn('Kararını bekleyen öneri yok.',b)
    def test_kabul_formu_projeli(self):
        self.oneri(title='A',proje='/yol/ornek-uygulama')
        b=self.sayfa()
        self.assertIn('Nerede hatırlansın?',b);self.assertIn('Yalnızca ornek-uygulama projesinde',b);self.assertIn('Tüm projelerde',b)
        self.assertIn('<input type="radio" name="kapsam" value="proje" checked>',b)
        self.assertIn('<input type="radio" name="kapsam" value="genel">',b)
        self.assertEqual(b.count('>Hafızaya ekle<'),1);self.assertIn('class="ana"',b)
        self.assertNotIn('Proje belirtilmemiş',b)
    def test_kabul_formu_projesiz(self):
        self.oneri(title='A',proje=None)
        b=self.sayfa()
        self.assertIn('<input type="radio" name="kapsam" value="genel" checked>',b);self.assertNotIn('value="proje"',b)
        self.assertIn('Proje belirtilmemiş. Bu öneriyi yalnızca tüm projeler için kaydedebilirsin.',b);self.assertIn('>Hafızaya ekle<',b)
    def test_kabul_formu_basliksiz(self):
        self.oneri(title='')
        b=self.sayfa()
        self.assertNotIn('action="/kabul"',b);self.assertNotIn('Hafızaya ekle',b)
        self.assertIn('Başlıksız eski öneri yalnızca reddedilebilir.',b);self.assertIn('action="/ret"',b)
    def test_ret_formu_zorunlu_gerekce(self):
        self.oneri(title='A')
        b=self.sayfa()
        self.assertIn('<summary>Reddet</summary>',b);self.assertIn('Neden reddediyorsun? (zorunlu)',b)
        self.assertRegex(b,r'<input type="text" id="ret-[^"]+" name="gerekce" required>')
        self.assertIn('Öneri hafızaya eklenmez, gerekçen kaydedilir.',b);self.assertIn('>Öneriyi reddet<',b)
        self.assertRegex(b,r'<label for="(ret-[^"]+)">Neden')
    def test_oneri_formlari_secili_geceyi_tasir(self):
        self.oneri(title='A');self.ozet(kosu='k1',taranan=1,dokunma=1)
        b=self.istek('GET','/?gece=k1',cerez=self.giris())[2]
        self.assertGreaterEqual(b.count('name="gece" value="k1"'),2)
    def test_ozet_kota_durdu(self):
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=9,dokunma=4,kisalt=1,kota=2,durduruldu=1))),
            "9 not seçildi, 5'i gözden geçirildi: 4'üne dokunulmadı, 1'i düzeltildi, 2'sinde kota doldu. Kullanım sınırı dolduğu için bakım yarıda kaldı.")
        self.ozet(taranan=9,dokunma=4,kisalt=1,kota=2,durduruldu=1)
        b=self.sayfa()
        self.assertIn('9 not seçildi, 5&#x27;i gözden geçirildi',b);self.assertNotIn('9 not gözden geçirildi',b)
    def test_ozet_durduruldu_ve_yarida(self):
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=5,dokunma=2,durduruldu=1))),"5 not seçildi, 2'si gözden geçirildi: 2'sine dokunulmadı. Bakım durduruldu.")
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=5,dokunma=1,kisalt=1),yarida=True)),"5 not seçildi, 2'si gözden geçirildi: 1'ine dokunulmadı, 1'i düzeltildi. Bakım yarıda kaldı.")
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=3,dokunma=1))),"3 not seçildi, 1'i gözden geçirildi: 1'ine dokunulmadı. Bakım yarıda kaldı.")
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=0),yarida=True)),'Gözden geçirilen not yok. Bakım yarıda kaldı.')
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=4,dokunma=4))),"4 not gözden geçirildi: 4'üne dokunulmadı.")
    def test_kota_ve_hata_satiri_yapildi_gibi_gorunmez(self):
        for i,d in enumerate(('kota','hata','atlandi','private')):
            gece_kayit.ekle(self.root,dict(kosu='k1',kimlik=f'notes/n{i}.md',karar='kisalt',gerekce='g',durum=d))
        gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/n9.md',karar='arsiv',gerekce='g',durum='kota'))
        self.ozet(taranan=5,kota=2,hata=1,atlanan=1,private=1,durduruldu=1)
        b=self.sayfa()
        for m in ('Düzeltilemedi — kullanım sınırı doldu','Düzeltilemedi — hata','Atlandı','Okunmadı — gizli bilgi','Arşivlenemedi — kullanım sınırı doldu'):self.assertIn(f'>{m}<',b)
        for yasak in ('>Düzeltildi<','>Arşivlendi<','>Düzeltme<','>Arşiv<'):self.assertNotIn(yasak,b)
    def test_geri_dugmesi_metinleri(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertIn('>Notun önceki hâline dön<',b);self.assertNotIn('Geri al<',b)
    def test_arsiv_geri_dugmesi_metni(self):
        self.arsiv_satiri()
        self.assertIn('>Arşivden çıkar<',self.sayfa())
    def test_bayat_not_duzeltme_dugmesi_yok(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        b=self.sayfa()
        self.assertIn('Bu not daha sonra değişti. Yeni değişiklikleri korumak için geri alınamıyor.',b)
        self.assertNotIn('action="/geri"',b);self.assertNotIn('Notun önceki hâline dön',b)
    def test_bayat_not_arsiv_dugmesi_yok(self):
        n,s=self.arsiv_satiri()
        n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        b=self.sayfa()
        self.assertIn('Bu not daha sonra değişti.',b);self.assertNotIn('Arşivden çıkar',b);self.assertNotIn('action="/geri"',b)
    def test_okunamayan_not_dugmesi_yok(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        n.yol.unlink()
        b=self.sayfa()
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('action="/geri"',b)
    def test_geri_sonrasi_yonlendirme(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        c=self.giris()
        b=self.istek('GET','/',cerez=c)[2]
        self.assertIn(f'id="kart-{s["id"]}"',b)
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='k1'),c)
        u=urlsplit(h['Location']);q=parse_qs(u.query)
        self.assertEqual((k,q['gece'],q['ileti'],u.fragment),(303,['k1'],['Not önceki hâline döndü.'],f'kart-{s["id"]}'))
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='k1'),c)
        u=urlsplit(h['Location'])
        self.assertEqual(parse_qs(u.query)['ileti'],['Bu kayıt zaten geri alındı.']);self.assertNotIn(s['id'],u.query)
    def test_arsiv_geri_iletisi(self):
        n,s=self.arsiv_satiri()
        self.assertEqual(self.post(self.giris(),'/geri',kayit=s['id']),'Not arşivden çıkarıldı.')
    def test_kabul_ret_yonlendirme_ve_iletiler(self):
        a=self.oneri(title='A',proje='/yol/ornek-uygulama');b=self.oneri(title='B',time=2000);d=self.oneri(title='C',time=3000)
        self.ozet(kosu='k1',taranan=1,dokunma=1)
        c=self.giris()
        sonuc={}
        for ad,yol,f in (('proje','/kabul',dict(oneri=a,kapsam='proje',gece='k1')),('genel','/kabul',dict(oneri=b,kapsam='genel',gece='k1')),('ret','/ret',dict(oneri=d,gerekce='gereksiz',gece='k1'))):
            k,h,_=self.istek('POST',yol,f,c);u=urlsplit(h['Location'])
            sonuc[ad]=(k,parse_qs(u.query)['gece'],parse_qs(u.query)['ileti'][0],u.fragment)
        self.assertEqual(sonuc['proje'],(303,['k1'],'Öneri yalnızca ornek-uygulama projesi için hafızaya eklendi.','oneriler'))
        self.assertEqual(sonuc['genel'][2:],('Öneri tüm projeler için hafızaya eklendi.','oneriler'))
        self.assertEqual(sonuc['ret'][2:],('Öneri reddedildi.','oneriler'))
        k,h,_=self.istek('POST','/ret',dict(oneri=a,gerekce='x'),c)  # gece yok: yine çalışır
        self.assertEqual(k,303);self.assertNotIn('gece',parse_qs(urlsplit(h['Location']).query))
    def test_hata_iletisinde_kimlik_yok(self):
        a=self.oneri(title='A');c=self.giris()
        self.post(c,'/ret',oneri=a,gerekce='x')
        m=self.post(c,'/kabul',oneri=a,kapsam='genel')
        self.assertEqual(m,'Bu öneri için zaten karar verilmiş.');self.assertNotIn(a,m)
        self.assertEqual(panel._kimliksiz('Kayıt 0123abcd9f bulunamadı.'),'Kayıt bulunamadı.')
        self.assertEqual(self.post(c,'/ret',oneri=self.oneri(title='B',time=5),gerekce=' '),'Gerekçe boş olamaz.')
    def test_uzun_silinti_katlanir(self):
        uzun=' '.join(f'kelime{i}' for i in range(90))
        n,s=self.satir(f'# T\n\n{uzun}\n',lambda m:m.replace(uzun,'Kısa yeni metin.'));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertIn('<summary>Eski metnin tamamını göster</summary>',b);self.assertIn('class="once uzun"',b)
        ust,alt=b.split('<summary>Eski metnin tamamını göster</summary>')
        self.assertNotIn('kelime80',ust.split('class="once uzun"')[1]);self.assertIn('kelime80',alt.split('</details>')[0])
        self.assertIn('<ins>Kısa</ins>',b);self.assertIn('.once.uzun del{text-decoration:none}',b)
    def test_kisa_silinti_katlanmaz(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertNotIn('Eski metnin tamamını göster',b);self.assertNotIn('class="once uzun"',b)
    def test_klasoru_bulunamayan_projeler(self):
        self.gece_notu('notes/b.md','arandiginda','# B\n',proje='/yok/uzun/klasor-x');self.gece_notu('notes/c.md','arandiginda','# C\n',proje='/yok/uzun/klasor-x')
        self.gece_notu('notes/d.md','arandiginda','# D\n',proje='/yok/baska')
        b=self.sayfa()
        self.assertIn('Klasörü bulunamayan projeler (2)',b);self.assertEqual(b.count('Klasörü bulunamayan projeler (2)'),2)
        self.assertIn('Bu projelerin klasörleri bulunamadı. Notlar hafızada duruyor.',b)
        self.assertIn('<strong>klasor-x</strong> <small>2 not</small>',b);self.assertIn('<summary>Konumu göster</summary><p class="yol">/yok/uzun/klasor-x</p>',b)
        self.assertNotIn('title="/yok',b);self.assertNotIn('Klasörsüz',b)
    def test_bolum_sirasi(self):
        self.oneri(title='A')
        self.gece_notu('notes/d.md','arandiginda','# D\n',title='Dok',proje='/x/alfa')
        gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/d.md',karar='dokunma',gerekce='iyi',durum='uygulandi'))
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'),yol='notes/e.md');self.ozet(dokunma=1,kisalt=1,taranan=2)
        b=self.sayfa()
        m=b.split('<main>')[1]
        sira=[m.index(x) for x in ('Bekçi · Gece bakımı','id="oneriler"','id="son-gece"','class="kart" id="kart-','Dokunulmayan notlar (1)','id="onceki"','id="klasorsuz"')]
        self.assertEqual(sira,sorted(sira))
        nav=b.split('<nav>')[1].split('</nav>')[0]
        self.assertEqual(re.findall(r'href="#([^"]+)"',nav),['oneriler','son-gece','onceki','klasorsuz'])
    def test_gece_gezintisi(self):
        self.ozet(kosu='k1',taranan=1,dokunma=1)
        gece_kayit.ekle(self.root,dict(kosu='k2',tur='ozet',zaman=2**31,sayilar={}))
        c=self.giris()
        b=self.istek('GET','/',cerez=c)[2]
        self.assertIn('<h2>Son 7 gece</h2>',b);self.assertEqual(b.count('Görüntülenen gece'),1);self.assertNotIn('Son geceye dön',b)
        self.assertRegex(b,r'<li class="secili"><a href="/\?gece=k2">[^<]*</a> <span class="rozet dikkat">Görüntülenen gece</span>')
        b=self.istek('GET','/?gece=k1',cerez=c)[2]
        self.assertIn('<a href="/">Son geceye dön</a>',b)
        self.assertRegex(b,r'<li class="secili"><a href="/\?gece=k1">[^<]*</a> <span class="rozet dikkat">Görüntülenen gece</span>')
    def test_kota_son_notta_da_yarida_kaldi_der(self):
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=3,dokunma=2,kota=1))),"3 not seçildi, 2'si gözden geçirildi: 2'sine dokunulmadı, 1'inde kota doldu. Kullanım sınırı dolduğu için bakım yarıda kaldı.")
        self.assertEqual(panel._cumle(dict(sayilar=dict(taranan=2,kota=2))),"2 not seçildi, 0'ı gözden geçirildi: 2'sinde kota doldu. Kullanım sınırı dolduğu için bakım yarıda kaldı.")
    def test_eski_dosya_yoksa_geri_dugmesi_yok(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        (self.root/s['eski_dosya']).unlink()
        b=self.sayfa()
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('action="/geri"',b)
        self.assertNotIn('Fark okunamadı.',b)
    def test_eski_dosya_disarida_geri_dugmesi_yok(self):
        n,s=self.satir('# T\n\nuzun uzun metin.\n',lambda m:m.replace('uzun uzun','kısa'));self.ozet(kisalt=1,taranan=1)
        dis=self.root/'dis-yedek.md';dis.write_bytes((self.root/s['eski_dosya']).read_bytes())
        satirlar=[json.loads(l) for l in (self.root/'state/gece/kararlar.jsonl').read_text().splitlines()]
        for x in satirlar:
            if x.get('id')==s['id']:x['eski_dosya']='dis-yedek.md'
        (self.root/'state/gece/kararlar.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in satirlar))
        b=self.sayfa()
        self.assertIn('Yeni değişiklikleri korumak için geri alınamıyor.',b);self.assertNotIn('action="/geri"',b)
    def test_proje_ve_klasor_yolu_kacislanir(self):
        x='<b>"x"<i>'
        self.oneri(title='A',proje='/yol/'+x)
        self.gece_notu('notes/b.md','arandiginda','# B\n',proje='/yok/'+x)
        b=self.sayfa()
        self.assertNotIn('<b>',b);self.assertNotIn('<i>',b)
        self.assertIn('Yalnızca &lt;b&gt;&quot;x&quot;&lt;i&gt; projesinde',b)
        self.assertIn('<p class="yol">/yok/&lt;b&gt;&quot;x&quot;&lt;i&gt;</p>',b)
    def test_geri_kayit_alaninda_baslik_enjeksiyonu_yok(self):
        c=self.giris()
        k,h,_=self.istek('POST','/geri',dict(kayit='ab\r\nSet-Cookie: x=1"<b>',gece='k1'),c)
        self.assertEqual(k,303)
        self.assertNotIn('Set-Cookie',h);self.assertNotIn('\r',h['Location']);self.assertNotIn('\n',h['Location'])
        self.assertNotIn('"',h['Location']);self.assertNotIn('<',h['Location'])
        self.assertIn('%0D%0A',urlsplit(h['Location']).fragment)

    def test_uzun_duzenlenen_paragraf_katlanmaz(self):
        govde=' '.join(f'kelime{i}' for i in range(45))+' ESKIKELIME '+' '.join(f'son{i}' for i in range(45))
        self.assertGreater(len(govde),400)
        n,s=self.satir(f'# T\n\n{govde}\n',lambda m:m.replace('ESKIKELIME','YENIKELIME'));self.ozet(kisalt=1,taranan=1)
        b=self.sayfa()
        self.assertNotIn('Eski metnin tamamını göster',b);self.assertNotIn('class="once uzun"',b)
        self.assertIn('<del>ESKIKELIME</del>',b);self.assertIn('<ins>YENIKELIME</ins>',b)
    def test_referrer_policy_origin_null_olmasin(self):
        # no-referrer olursa Chromium form POST'ta "Origin: null" yollar ve Origin denetimi tüm POST'ları reddeder
        c=self.giris();k,h,_=self.istek('GET','/',cerez=c)
        self.assertEqual(h['Referrer-Policy'],'same-origin')
        self.assertEqual(self.istek('POST','/ret',dict(oneri='a',gerekce='x'),c,origin='null')[0],403)  # katı denetim korunur
    def test_alt_bilgi_ve_boyutlar(self):
        b=self.sayfa()
        self.assertEqual(b.count('Panel 30 dakika işlem yapılmazsa kapanır. Gece bakımı devam eder.'),2)
        self.assertIn('.yan-alt{margin-top:auto',b);self.assertIn('.sayfa-alt{display:none',b)
        for ks in ('min-height:44px','.rozet{display:inline-block;font-family:var(--mono);font-size:13px'):self.assertIn(ks,b)
        self.assertNotIn('<script',b);self.assertNotIn('onclick',b)

class Yarida(PanelTaban):
    def test_ozetsiz_kosu_listelenir_ve_geri_alinir(self):
        n,eski,s=self.kisalt_satiri(kosu='yarim')
        satirlar=[x for x in (json.loads(l) for l in (self.root/'state/gece/kararlar.jsonl').read_text().splitlines()) if x.get('tur')!='ozet']
        (self.root/'state/gece/kararlar.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in satirlar))
        g,=panel.geceler(self.root)
        self.assertEqual((g['kosu'],g['sayilar']['kisalt'],g['sayilar']['taranan'],g['sayilar']['durduruldu']),('yarim',1,1,1))
        c=self.giris()
        _,_,b=self.istek('GET','/',cerez=c)
        self.assertIn('yarıda kaldı',b);self.assertIn('<ins>Kısa.</ins>',b)
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Not önceki hâline döndü.')
        self.assertEqual(n.yol.read_bytes(),eski)
    def test_birlesik_siralama_ve_sinir(self):
        for i in range(7):
            gece_kayit.ekle(self.root,dict(kosu=f'g{i}',tur='ozet',zaman=1000+i,sayilar={}))
        gece_kayit.ekle(self.root,dict(kosu='yarim',kimlik='x',karar='dokunma',durum='uygulandi',zaman=5000,gerekce='g'))
        gece_kayit.ekle(self.root,dict(kosu='eski',kimlik='x',karar='dokunma',durum='uygulandi',zaman=1,gerekce='g'))
        l=[g['kosu'] for g in panel.geceler(self.root)]
        self.assertEqual(l,['yarim']+[f'g{i}' for i in range(6,0,-1)])

class Islemler(PanelTaban):
    def test_geri_al_dugmesi(self):
        n,eski,s=self.kisalt_satiri();c=self.giris()
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Not önceki hâline döndü.')
        self.assertEqual(n.yol.read_bytes(),eski)
    def test_geri_sonrasi_secili_gece_korunur(self):
        n,eski,s=self.kisalt_satiri(kosu='k1')
        gece_kayit.ekle(self.root,dict(kosu='k2',tur='ozet',zaman=2**31,sayilar={}))
        c=self.giris()
        _,_,b=self.istek('GET','/?gece=k1',cerez=c)
        self.assertIn('name="gece" value="k1"',b)
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='k1'),c)
        q=parse_qs(urlsplit(h['Location']).query)
        self.assertEqual((k,q['gece'],q['ileti']),(303,['k1'],['Not önceki hâline döndü.']))
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='yok'),c)
        self.assertNotIn('gece',parse_qs(urlsplit(h['Location']).query))
    def test_ikinci_geri_alma_iletisi(self):
        n,eski,s=self.kisalt_satiri();c=self.giris()
        self.post(c,'/geri',kayit=s['id'])
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Bu kayıt zaten geri alındı.')
    def test_kabul_ve_ret(self):
        a=self.oneri(title='Genel kural',text='Metin bir');b=self.oneri(title='Öteki',text='Metin iki',time=2000)
        c=self.giris()
        self.assertEqual(self.post(c,'/kabul',oneri=a,kapsam='genel'),'Öneri tüm projeler için hafızaya eklendi.')
        self.assertTrue(any(n.baslik=='Genel kural' for n in notlar.tara(self.v)))
        self.assertEqual(self.post(c,'/ret',oneri=b,gerekce='gereksiz'),'Öneri reddedildi.')
        self.assertEqual(havuz.kararlar(self.root)[b]['outcome'],'ret')
        self.assertEqual(havuz.bekleyenler(self.root),[])
    def test_havuz_hatasi_gorunur(self):
        a=self.oneri(title='');c=self.giris()
        self.assertEqual(self.post(c,'/kabul',oneri=a,kapsam='genel'),'Başlıksız eski öneri kabul edilemez; yalnız reddedilebilir.')
    def test_mesgul_kilit_iletisi(self):
        n,_,s=self.kisalt_satiri();c=self.giris();once=n.yol.read_bytes()
        with (self.root/'write.lock').open('a') as l:
            import fcntl;fcntl.flock(l,fcntl.LOCK_EX)
            self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Bekçi meşgul, biraz sonra yeniden dene.')
        self.assertEqual(n.yol.read_bytes(),once)
    def test_donukken_dugmeler_kapali(self):
        self.kisalt_satiri();self.oneri();kes.dondur(self.root)
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('disabled',b);self.assertIn(kes.DONDURMA_METNI,b)
    def test_geri_kabul_ret_donukken(self):
        n,_,s=self.kisalt_satiri();a=self.oneri();c=self.giris();once=n.yol.read_bytes()
        kes.dondur(self.root)
        for yol,f in (('/geri',dict(kayit=s['id'])),('/kabul',dict(oneri=a,kapsam='genel')),('/ret',dict(oneri=a,gerekce='x'))):
            self.assertEqual(self.post(c,yol,**f),kes.DONDURMA_METNI)
        self.assertEqual(n.yol.read_bytes(),once)
        self.assertEqual(len(havuz.bekleyenler(self.root)),1)
        self.assertFalse((self.root/'pool-kararlar.jsonl').exists())

class Baslat(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve();self.addCleanup(shutil.rmtree,self.root,True)
        self.root.chmod(0o700)
    def test_baslat_komut_dizisi(self):
        cagri,acilan,soketler=[],[],[]
        def sahte(args,**kw):
            cagri.append(args)
            if args[0]=='systemd-run':
                port=json.loads((self.root/'state/panel/baslat.json').read_text())['port']
                s=socket.socket();s.bind(('127.0.0.1',port));s.listen(1);soketler.append(s)
        self.addCleanup(lambda:[s.close() for s in soketler])
        o=io.StringIO();e=io.StringIO()
        with redirect_stdout(o),redirect_stderr(e):panel.baslat(self.root,systemd_run=sahte,ac=acilan.append,bekle=2)
        self.assertEqual(cagri[0],['systemctl','--user','stop','avenox-panel.service'])
        self.assertEqual(cagri[1][:6],['systemd-run','--user','--unit=avenox-panel','--collect','--quiet','/usr/bin/python3'])
        self.assertEqual(cagri[1][6:8],['-I','-B']);self.assertEqual(cagri[1][-2:],['sun',str(self.root)])
        b=json.loads((self.root/'state/panel/baslat.json').read_text())
        self.assertEqual(oct((self.root/'state/panel/baslat.json').stat().st_mode&0o777),'0o600')
        self.assertEqual(acilan,[f"http://127.0.0.1:{b['port']}/?k={b['anahtar']}"])
        self.assertNotIn(b['anahtar'],o.getvalue()+e.getvalue())
    def test_baslat_kapi_acilmazsa_hata(self):
        with self.assertRaises(RuntimeError):panel.baslat(self.root,systemd_run=lambda a,**k:None,ac=lambda u:self.fail(),bekle=0.2)
        self.assertFalse((self.root/'state/panel/baslat.json').exists())
    def test_durdur_sessiz_cagirir(self):
        cagri=[]
        panel.durdur(lambda a,**k:cagri.append((a,k)))
        self.assertEqual(cagri,[(['systemctl','--user','stop','avenox-panel.service'],dict(sessiz=True))])
    def test_calistir_sessiz_stderr_gizler(self):
        with mock.patch.object(panel.subprocess,'run') as m:
            panel.calistir(['x'],sessiz=True);panel.calistir(['y'])
        self.assertEqual(m.call_args_list[0].kwargs['stderr'],subprocess.DEVNULL)
        self.assertIsNone(m.call_args_list[1].kwargs['stderr'])
    def test_durdurma_hatasi_yok_sayilir(self):
        def sahte(a,**k):
            if a[0]=='systemctl':raise OSError
            raise RuntimeError('dur')
        with self.assertRaises(RuntimeError):panel.baslat(self.root,systemd_run=sahte,ac=lambda u:None,bekle=0.1)
    def test_hafiza_panel_komutlari(self):
        with mock.patch.object(panel,'baslat') as b,mock.patch.object(panel,'calistir') as c,mock.patch.object(panel,'ac') as a:
            o=io.StringIO()
            with redirect_stdout(o):self.assertEqual(hafiza.run(self.root,['panel']),0)
            self.assertEqual(o.getvalue(),'Panel açıldı\n')
            b.assert_called_once_with(self.root,systemd_run=c,ac=a)
            o=io.StringIO()
            with redirect_stdout(o):self.assertEqual(hafiza.run(self.root,['panel-kapat']),0)
            self.assertEqual(o.getvalue(),'Panel kapatıldı\n')
            c.assert_called_once_with(['systemctl','--user','stop','avenox-panel.service'],sessiz=True)

class KaynakVeTamNot(PanelTaban):
    SIR='sk-'+'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8'
    def kayit(self,yol,karar='arsiv',govde='# Başlık\n\nGövde metni.\n',kosu='k1',**meta):
        self.gece_notu(yol,meta.pop('yukle','arandiginda'),govde,**meta);self.esitle()
        s=gece_kayit.ekle(self.root,dict(kosu=kosu,kimlik=yol,karar=karar,gerekce='yinelenen',durum=meta.pop('durum_satir','uygulandi')))
        gece_kayit.ekle(self.root,dict(kosu=kosu,tur='ozet',sayilar={}))
        return s
    def cerez_al(self):
        if not hasattr(self,'_cerez'):self._cerez=self.giris()
        return self._cerez
    def ana(self):
        _,_,b=self.istek('GET','/',cerez=self.cerez_al());return b
    def kaynak(self,b):
        m=re.search(r'<p class="soluk kaynak">(.*?)</p>',b,re.S);self.assertTrue(m,'kaynak satırı yok');return m[1]
    def sayfa_al(self,yol,cerez=True):
        return self.istek('GET',yol,cerez=self.cerez_al() if cerez else None)
    # --- Parça 3 ---
    def test_kart_proje_notu(self):
        s=self.kayit('notes/a.md')
        k=self.kaynak(self.ana())
        self.assertIn('Geldiği yer: ~/is/proje',k)
        self.assertIn('Kapsam: Yalnız proje projesi',k);self.assertIn('Aranınca bulunur',k)
        self.assertIn(f'href="/not?kayit={s["id"]}&amp;gece=k1"',k);self.assertTrue(k.rstrip().endswith('Notun tamamını gör</a>'))
    def test_kart_kaynak_neden_ustunde_ve_her_zaman(self):
        self.kayit('notes/a.md',yukle='her-zaman')
        b=self.ana()
        self.assertLess(b.index('Geldiği yer:'),b.index('Neden: yinelenen'))
        self.assertIn('Her oturumda yüklenir',b)
    def test_kart_kapsam_gun_ve_genel(self):
        self.kayit('notes/a.md',kapsam='gun',proje=None)
        self.assertIn('Kapsam: Yalnız bugün',self.kaynak(self.ana()))
    def test_kart_claude_klasoru_genel_notu(self):
        self.kayit('notes/claude/-home-is-proje/a.md',kapsam='genel',proje=None)
        with mock.patch.object(panel,'KOK',self.tmp):
            k=self.kaynak(self.ana())
        self.assertIn('Geldiği yer: ~/is/proje ·',k);self.assertIn('Kapsam: Tüm projeler',k)
    def test_kart_claude_klasoru_arsivde(self):
        self.kayit('arsiv/claude/-home-is-proje/a.md',kapsam='genel',proje=None,durum='arsiv')
        with mock.patch.object(panel,'KOK',self.tmp):
            self.assertIn('Geldiği yer: ~/is/proje ·',self.kaynak(self.ana()))
    def test_kart_cozulemeyen_kod(self):
        self.kayit('notes/claude/-yok-yer/a.md',kapsam='genel',proje=None)
        with mock.patch.object(panel,'KOK',self.tmp):
            self.assertIn('Geldiği yer: -yok-yer (klasör bulunamadı) ·',self.kaynak(self.ana()))
    def test_kart_wiki_notu(self):
        self.kayit('wiki/entities/a.md',kapsam='genel',proje=None)
        self.assertIn('Geldiği yer: Ortak kasa · wiki/entities ·',self.kaynak(self.ana()))
    def test_kart_kod_onbellegi_bir_kez_cozer(self):
        for i in range(3):self.kayit(f'notes/claude/-yok-yer/n{i}.md',kapsam='genel',proje=None)
        with mock.patch.object(panel,'KOK',self.tmp),mock.patch.object(panel.ae,'klasor_yolu',return_value=None) as m:
            self.ana()
        self.assertEqual(m.call_count,1)
    def test_kart_okunamayan_notta_kaynak_satiri_yok(self):
        gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/yok.md',karar='arsiv',gerekce='g',durum='uygulandi'))
        gece_kayit.ekle(self.root,dict(kosu='k1',tur='ozet',sayilar={}))
        b=self.ana()
        self.assertNotIn('Geldiği yer',b);self.assertNotIn('Notun tamamını gör',b)
    def test_kaynak_satiri_kacislanir(self):
        self.kayit('notes/claude/-<b>x/a.md',kapsam='genel',proje=None)
        b=self.ana()
        self.assertNotIn('<b>x',b)
    # --- Parça 4 ---
    def test_not_cerezsiz_reddedilir(self):
        s=self.kayit('notes/a.md')
        k,_,b=self.sayfa_al('/not?kayit='+s['id'],cerez=False)
        self.assertEqual(k,403);self.assertNotIn('Gövde metni',b)
    def test_not_gecerli_satir_govde_gorunur(self):
        s=self.kayit('notes/a.md',ozet='Kısa özet')
        k,h,b=self.sayfa_al('/not?kayit='+s['id']+'&gece=k1')
        self.assertEqual(k,200)
        for m in ('<h1>Eski başlık</h1>','Gövde metni.','Kısa özet','Geldiği yer: ~/is/proje'):self.assertIn(m,b)
        self.assertIn('white-space:pre-wrap',b);self.assertNotIn('"title"',b)
        self.assertIn(f'href="/?gece=k1#kart-{s["id"]}">Panele dön',b)
        self.assertIn("default-src 'none'",h['Content-Security-Policy']);self.assertEqual(h['Referrer-Policy'],'same-origin')
    def test_not_gece_dogrulanmamissa_yalniz_kart(self):
        s=self.kayit('notes/a.md')
        _,_,b=self.sayfa_al('/not?kayit='+s['id']+'&gece='+quote('"><script>x'))
        self.assertIn(f'href="/#kart-{s["id"]}">Panele dön',b);self.assertNotIn('<script>x',b)
        _,_,b=self.sayfa_al('/not?kayit='+s['id'])
        self.assertIn(f'href="/#kart-{s["id"]}">Panele dön',b)
    def test_not_bilinmeyen_ve_eksik_id_404(self):
        self.kayit('notes/a.md')
        for yol in ('/not?kayit=yok123','/not','/not?kayit=','/not?kayit=../../etc/passwd','/not?kayit='+quote('notes/a.md'),'/not?kayit=%2e%2e%2f%2e%2e%2fetc%2fpasswd'):
            with self.subTest(yol=yol):
                k,_,b=self.sayfa_al(yol)
                self.assertEqual(k,404);self.assertIn('Not bulunamadı.',b);self.assertNotIn('Gövde metni',b)
    def test_not_dokunma_ve_ozet_satiri_acilmaz(self):
        s=self.kayit('notes/a.md',karar='dokunma')
        self.assertEqual(self.sayfa_al('/not?kayit='+s['id'])[0],404)
        gece_kayit.ekle(self.root,dict(kosu='k2',tur='ozet',sayilar={},id='ozetid1'))
        self.assertEqual(self.sayfa_al('/not?kayit=ozetid1')[0],404)
    def test_not_geri_alindi_satiri_acilmaz(self):
        self.kayit('notes/a.md')
        g=gece_kayit.ekle(self.root,dict(kosu='k1',kimlik='notes/a.md',karar='arsiv',gerekce='g',durum='geri_alindi'))
        self.assertEqual(self.sayfa_al('/not?kayit='+g['id'])[0],404)
    def test_not_private_satir_gizli_metin(self):
        s=self.kayit('notes/a.md',durum_satir='private')
        k,_,b=self.sayfa_al('/not?kayit='+s['id'])
        self.assertEqual(k,200);self.assertIn('Bu not gizli bilgi içerdiği için panelde gösterilmiyor.',b)
        self.assertNotIn('Gövde metni',b);self.assertNotIn('Eski başlık',b.split('<main>')[1])
    def test_not_on_bilgi_private_gizli(self):
        s=self.kayit('notes/a.md',visibility='private')
        _,_,b=self.sayfa_al('/not?kayit='+s['id'])
        self.assertIn('panelde gösterilmiyor',b);self.assertNotIn('Gövde metni',b)
    def test_not_sir_iceren_gizli(self):
        s=self.kayit('notes/a.md',govde='# B\n\nanahtar '+self.SIR+'\n')
        _,_,b=self.sayfa_al('/not?kayit='+s['id'])
        self.assertIn('panelde gösterilmiyor',b);self.assertNotIn(self.SIR,b)
    def test_not_script_kacislanir(self):
        kotu='<script>alert(1)</script>'
        s=self.kayit('notes/a.md',govde=f'# {kotu}\n\n{kotu} gövde\n',ozet=kotu)
        _,_,b=self.sayfa_al('/not?kayit='+s['id'])
        self.assertIn('&lt;script&gt;',b);self.assertNotIn('<script>alert',b)

if __name__=='__main__':unittest.main()
