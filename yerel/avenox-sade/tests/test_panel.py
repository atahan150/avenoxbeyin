import sys, io, json, socket, shutil, tempfile, threading, unittest, http.client, subprocess, importlib.util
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
        self.assertIn('tekrar vardı',b);self.assertIn('-Birinci paragraf.',b);self.assertIn('+Kısa.',b);self.assertIn('Geri al',b)
    def test_sonradan_degisti(self):
        n,_,s=self.kisalt_satiri();n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Not sonradan değişti.',b);self.assertNotIn('+Kısa.',b)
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
        self.assertNotIn('Geri al',self.istek('GET','/',cerez=c)[2])
        self.assertIn('Geri al',self.istek('GET','/?gece=k1',cerez=c)[2])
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
        self.assertIn('<details>',b);self.assertIn('&lt;b&gt;eski&lt;/b&gt; metin',b);self.assertNotIn('<b>eski',b)
        self.assertIn('Geri al',b)
    def test_arsiv_karti_arsivde_degil(self):
        import yonet
        n,s=self.arsiv_satiri()
        yonet.flip(self.root,'restore',{n.kimlik:s['sonuc_sha']})
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Not arşivde değil.',b);self.assertNotIn('eski&lt;/b&gt;',b)
    def test_arsiv_karti_atlanmis_not_yazmaz(self):
        gece_kayit.ekle(self.root,dict(kosu='a1',kimlik='notes/a.md',karar='arsiv',gerekce='g',durum='atlandi'))
        gece_kayit.ekle(self.root,dict(kosu='a1',tur='ozet',sayilar={}))
        k,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertEqual(k,200);self.assertIn('arşiv',b);self.assertNotIn('Not arşivde değil.',b)
    def test_gece_etiketi_tarih_saat(self):
        z=1798171200
        gece_kayit.ekle(self.root,dict(kosu='ham-kosu-xyz',tur='ozet',zaman=z,sayilar={}))
        e=self.etiket(z)
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn(f'>{e}</a>',b);self.assertIn(f'<h2>Gece {e}</h2>',b)
        self.assertIn('href="/?gece=ham-kosu-xyz"',b)
        self.assertNotIn('>ham-kosu-xyz<',b);self.assertNotIn('Gece ham-kosu-xyz',b)
    def test_turkce_etiketler(self):
        self.kisalt_satiri()
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('kısaltma · uygulandı',b);self.assertNotIn('kisalt ·',b);self.assertNotIn('uygulandi',b)
    def test_bilinmeyen_etiket_kacislanir(self):
        gece_kayit.ekle(self.root,dict(kosu='k9',kimlik='notes/a.md',karar='arsiv',gerekce='g',durum='<i>x</i>'))
        gece_kayit.ekle(self.root,dict(kosu='k9',tur='ozet',sayilar={}))
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('&lt;i&gt;x&lt;/i&gt;',b);self.assertNotIn('<i>x',b)
    def test_arsiv_karti_sonradan_degisti(self):
        n,s=self.arsiv_satiri()
        n.yol.write_text(n.yol.read_text()+'\nek\n',encoding='utf-8')
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Not sonradan değişti.',b);self.assertNotIn('eski&lt;/b&gt;',b)
    def test_geri_alinmis_kayit(self):
        n,_,s=self.kisalt_satiri();gece.geri_al(self.root,s['id'])
        _,_,b=self.istek('GET','/',cerez=self.giris())
        self.assertIn('Geri alındı.',b);self.assertNotIn('action="/geri"',b)

class Yarida(PanelTaban):
    def test_ozetsiz_kosu_listelenir_ve_geri_alinir(self):
        n,eski,s=self.kisalt_satiri(kosu='yarim')
        satirlar=[x for x in (json.loads(l) for l in (self.root/'state/gece/kararlar.jsonl').read_text().splitlines()) if x.get('tur')!='ozet']
        (self.root/'state/gece/kararlar.jsonl').write_text(''.join(json.dumps(x)+'\n' for x in satirlar))
        g,=panel.geceler(self.root)
        self.assertEqual((g['kosu'],g['sayilar']['kisalt'],g['sayilar']['taranan'],g['sayilar']['durduruldu']),('yarim',1,1,1))
        c=self.giris()
        _,_,b=self.istek('GET','/',cerez=c)
        self.assertIn('yarıda kaldı',b);self.assertIn('+Kısa.',b)
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Geri alındı.')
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
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Geri alındı.')
        self.assertEqual(n.yol.read_bytes(),eski)
    def test_geri_sonrasi_secili_gece_korunur(self):
        n,eski,s=self.kisalt_satiri(kosu='k1')
        gece_kayit.ekle(self.root,dict(kosu='k2',tur='ozet',zaman=2**31,sayilar={}))
        c=self.giris()
        _,_,b=self.istek('GET','/?gece=k1',cerez=c)
        self.assertIn('name="gece" value="k1"',b)
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='k1'),c)
        q=parse_qs(urlsplit(h['Location']).query)
        self.assertEqual((k,q['gece'],q['ileti']),(303,['k1'],['Geri alındı.']))
        k,h,_=self.istek('POST','/geri',dict(kayit=s['id'],gece='yok'),c)
        self.assertNotIn('gece',parse_qs(urlsplit(h['Location']).query))
    def test_ikinci_geri_alma_iletisi(self):
        n,eski,s=self.kisalt_satiri();c=self.giris()
        self.post(c,'/geri',kayit=s['id'])
        self.assertEqual(self.post(c,'/geri',kayit=s['id']),'Bu kayıt zaten geri alındı.')
    def test_kabul_ve_ret(self):
        a=self.oneri(title='Genel kural',text='Metin bir');b=self.oneri(title='Öteki',text='Metin iki',time=2000)
        c=self.giris()
        self.assertTrue(self.post(c,'/kabul',oneri=a,kapsam='genel').startswith('Kabul edildi'))
        self.assertTrue(any(n.baslik=='Genel kural' for n in notlar.tara(self.v)))
        self.assertEqual(self.post(c,'/ret',oneri=b,gerekce='gereksiz'),'Reddedildi.')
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
        def sahte(args):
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
        with self.assertRaises(RuntimeError):panel.baslat(self.root,systemd_run=lambda a:None,ac=lambda u:self.fail(),bekle=0.2)
        self.assertFalse((self.root/'state/panel/baslat.json').exists())
    def test_durdurma_hatasi_yok_sayilir(self):
        def sahte(a):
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
            c.assert_called_once_with(['systemctl','--user','stop','avenox-panel.service'])

if __name__=='__main__':unittest.main()
