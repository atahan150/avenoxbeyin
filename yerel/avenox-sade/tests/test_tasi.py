import sys, io, json, shutil, tarfile, tempfile, unittest, importlib.machinery, importlib.util
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import istemci, havuz, kes, fihrist, tasi

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.root.mkdir(mode=0o700)
        istemci.engine(self.root,['init'])
        self.eski=self.tmp/'eski-ad'
        self.yeni=self.tmp/'yeni-ad'
        self.yeni.mkdir()
        self.yedek=self.tmp/'yedekler'
    def yaz_not(self,ad,proje,alt='notes',durum='etkin'):
        p=self.root/'vault'/alt/ad
        p.parent.mkdir(parents=True,exist_ok=True)
        meta=dict(title=ad,kapsam='proje',yukle='arandiginda',proje=str(proje),durum=durum)
        p.write_text('---\n'+json.dumps(meta,ensure_ascii=False)+'\n---\n# '+ad+'\n\nmetin\n',encoding='utf-8')
        return p
    def satir(self,dosya,**k):
        with (self.root/dosya).open('a') as f:f.write(json.dumps(k,ensure_ascii=False)+'\n')
    def satirlar(self,dosya):
        return [json.loads(x) for x in (self.root/dosya).read_text().splitlines()]
    def kurulum(self):
        self.yaz_not('a.md',self.eski)
        self.yaz_not('b.md',self.eski/'alt')
        self.yaz_not('c.md',self.eski,alt='arsiv',durum='arsiv')
        self.satir('audit.jsonl',outcome='project',reason='r',time=1,project=fihrist.key(self.eski),ref='notes/a.md')
        self.satir('pool.jsonl',scope='project',text='öneri',reason='r',title='T',project=fihrist.key(self.eski/'alt'),proje=str(self.eski/'alt'),time=1000)
        istemci.engine(self.root,['sync'],timeout=600)
    def snapshot(self):
        out={}
        for p in sorted(self.root.rglob('*')):
            if p.is_file() and p.name not in ('tasima.lock',):out[str(p.relative_to(self.root))]=p.read_bytes()
        return out

class TasiSinavi(Taban):
    def test_notlar_karar_ve_oneri_tasinir(self):
        self.kurulum()
        r=tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual((r['notlar'],r['kararlar'],r['oneriler']),(3,1,1))
        self.assertTrue(Path(r['yedek']).is_file())
        with tarfile.open(r['yedek']) as t:self.assertIn('vault',t.getnames())
        v=self.root/'vault'
        from notlar import oku
        self.assertEqual(oku(v,'notes/a.md').proje,str(self.yeni))
        self.assertEqual(oku(v,'notes/b.md').proje,str(self.yeni/'alt'))
        self.assertEqual(oku(v,'arsiv/c.md').proje,str(self.yeni))
        self.assertEqual(self.satirlar('audit.jsonl')[0]['project'],fihrist.key(self.yeni))
        p=self.satirlar('pool.jsonl')[0]
        self.assertEqual((p['proje'],p['project']),(str(self.yeni/'alt'),fihrist.key(self.yeni/'alt')))
        self.assertEqual(oct((self.root/'pool.jsonl').stat().st_mode&0o777),'0o600')
    def test_crlf_not_tasinir(self):
        p=self.root/'vault/notes/a.md';p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(('---\ntitle: a\nkapsam: proje\nyukle: arandiginda\nproje: '+str(self.eski)+'\ndurum: etkin\n---\n# a\n').replace('\n','\r\n').encode())
        istemci.engine(self.root,['sync'],timeout=600)
        pl=tasi.planla(self.root,self.eski,self.yeni)
        self.assertIn(pl['notlar'][0][2],p.read_bytes().decode('utf-8'))
        r=tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual(r['notlar'],1)
        from notlar import oku
        self.assertEqual(oku(self.root/'vault','notes/a.md').proje,str(self.yeni))
    def test_yedekler_ayri_ve_ozel(self):
        self.kurulum()
        a=tasi._yedekle(self.root,self.yedek);b=tasi._yedekle(self.root,self.yedek)
        self.assertNotEqual(a,b);self.assertTrue(Path(a).is_file() and Path(b).is_file())
        self.assertEqual(Path(a).stat().st_mode&0o777,0o600)
        self.assertEqual(self.yedek.stat().st_mode&0o777,0o700)
    def test_geri_yukle_yedekte_olmayan_klasoru_siler(self):
        self.kurulum()
        shutil.rmtree(self.root/'state')
        y=tasi._yedekle(self.root,self.yedek)
        with tarfile.open(y) as t:self.assertNotIn('state',t.getnames())
        (self.root/'state').mkdir();(self.root/'state'/'z').write_text('x')
        tasi._geri_yukle(self.root,y,'t1')
        self.assertFalse((self.root/'state').exists())
    def test_yeniden_yaz_hatada_tmp_birakmaz(self):
        p=self.root/'x.jsonl'
        with self.assertRaises(TypeError):tasi._yeniden_yaz(p,[dict(a=object())])
        self.assertFalse(p.with_name('x.jsonl.tmp').exists())
    def test_havuz_kimligi_ve_kararlar_korunur(self):
        self.kurulum()
        i=havuz.satirlar(self.root)[0]['id']
        havuz.ret(self.root,i,'olmaz')
        tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual([r['id'] for r in havuz.satirlar(self.root)],[i])
        self.assertEqual(havuz.bekleyenler(self.root),[])
    def test_reddedilecek_not_varsa_hic_yazmaz(self):
        self.kurulum()
        self.yaz_not('setup-x.md',self.eski)
        once=self.snapshot()
        with self.assertRaises(tasi.TasiHatasi) as e:tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertIn('Taşınamayan notlar var, hiçbir şey yazılmadı: notes/setup-x.md',str(e.exception))
        self.assertEqual(self.snapshot(),once)
        self.assertFalse(self.yedek.exists())
    def test_onkosullar(self):
        def hata(e,y):
            with self.assertRaises(tasi.TasiHatasi) as c:tasi.planla(self.root,e,y)
            return str(c.exception)
        self.assertEqual(hata(Path('goreli'),self.yeni),'Yollar mutlak olmalı.')
        self.assertEqual(hata(self.eski,self.tmp/'yok'),'Yeni klasör bulunamadı.')
        self.assertEqual(hata(self.yeni,self.yeni),'Eski ve yeni aynı.')
        self.assertEqual(hata(self.yeni,self.yeni/'alt'),'Yeni klasör eskinin altında olamaz.')
        (self.tmp/'duran').mkdir()
        self.assertEqual(hata(self.tmp/'duran',self.yeni),'Eski klasör hâlâ duruyor; önce klasörün adını değiştir.')
    def test_yalniz_audit_satiri_olan_eski_klasor_tasinir(self):
        self.satir('audit.jsonl',outcome='project',reason='r',time=1,project=fihrist.key(self.eski))
        r=tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual((r['notlar'],r['kararlar'],r['oneriler']),(0,1,0))
        self.assertTrue(Path(r['yedek']).is_file())
        self.assertEqual(self.satirlar('audit.jsonl')[0]['project'],fihrist.key(self.yeni))
    def test_eslesme_yok(self):
        self.yaz_not('a.md',self.tmp/'baska')
        once=self.snapshot()
        r=tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual(r,dict(notlar=0,kararlar=0,oneriler=0,yedek=None))
        self.assertEqual(self.snapshot(),once)
        self.assertFalse(self.yedek.exists())

    def dosyalar(self):
        d={str(p.relative_to(self.root)):p.read_bytes() for p in (self.root/'vault').rglob('*.md')}
        for n in ('audit.jsonl','pool.jsonl'):d[n]=(self.root/n).read_bytes()
        return d
    def geri_sinavi(self,mock_ctx):
        self.kurulum()
        (self.root/'state/isaret.txt').write_text('eski')
        once=self.dosyalar()
        with mock_ctx:
            with self.assertRaises(tasi.TasiHatasi) as e:tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertIn('her şey yedekten geri yüklendi. Yedek: '+str(self.yedek),str(e.exception))
        self.assertEqual(self.dosyalar(),once)
        self.assertEqual((self.root/'state/isaret.txt').read_text(),'eski')
        for ad in ('vault','state'):self.assertTrue(list(self.root.glob(ad+'.tasi-geri-*')))
    def bozar(self):
        (self.root/'state/isaret.txt').write_text('bozuk')
    def test_geri_not_dongusu_ortasinda(self):
        gercek=istemci.engine;sayac=[0]
        def f(root,args,payload=None,timeout=25):
            if args[0]=='note-edit':
                sayac[0]+=1
                if sayac[0]==2:self.bozar();raise RuntimeError('x')
            return gercek(root,args,payload,timeout)
        self.geri_sinavi(mock.patch.object(istemci,'engine',f))
    def test_geri_sync_basarisiz(self):
        gercek=istemci.engine
        def f(root,args,payload=None,timeout=25):
            if args[0]=='sync':self.bozar();raise RuntimeError('x')
            return gercek(root,args,payload,timeout)
        self.geri_sinavi(mock.patch.object(istemci,'engine',f))
    def test_geri_havuz_yazimi_basarisiz(self):
        gercek=tasi._yeniden_yaz
        def f(path,rows):
            if path.name=='pool.jsonl':self.bozar();raise OSError('x')
            return gercek(path,rows)
        self.geri_sinavi(mock.patch.object(tasi,'_yeniden_yaz',f))
    def test_kardes_oneki_dokunulmaz(self):
        self.kurulum()
        k=self.tmp/'eski-ad-2'
        self.yaz_not('d.md',k)
        self.satir('audit.jsonl',outcome='project',reason='r',time=2,project=fihrist.key(k))
        self.satir('pool.jsonl',scope='project',text='baska',reason='r',title='T',project=fihrist.key(k),proje=str(k),time=2000)
        istemci.engine(self.root,['sync'],timeout=600)
        r=tasi.uygula(self.root,self.eski,self.yeni,self.yedek)
        self.assertEqual((r['notlar'],r['kararlar'],r['oneriler']),(3,1,1))
        from notlar import oku
        self.assertEqual(oku(self.root/'vault','notes/d.md').proje,str(k))
        self.assertEqual(self.satirlar('audit.jsonl')[-1]['project'],fihrist.key(k))
        self.assertEqual(self.satirlar('pool.jsonl')[-1]['proje'],str(k))
    def test_sembolik_ust_klasor(self):
        gercek=self.tmp/'real';gercek.mkdir()
        (self.tmp/'link').symlink_to(gercek)
        eski=self.tmp/'link'/'eski-ad'
        self.yaz_not('a.md',gercek/'eski-ad')
        istemci.engine(self.root,['sync'],timeout=600)
        r=tasi.uygula(self.root,eski,self.yeni,self.yedek)
        self.assertEqual(r['notlar'],1)
        from notlar import oku
        self.assertEqual(oku(self.root/'vault','notes/a.md').proje,str(self.yeni))
        (gercek/'eski2'/'alt').mkdir(parents=True)
        with self.assertRaises(tasi.TasiHatasi) as e:tasi.planla(self.root,gercek/'eski2',self.tmp/'link'/'eski2'/'alt')
        self.assertEqual(str(e.exception),'Yeni klasör eskinin altında olamaz.')
    def test_yol_normallestirme(self):
        self.yaz_not('a.md',self.eski)
        istemci.engine(self.root,['sync'],timeout=600)
        (self.tmp/'x').mkdir()
        r=tasi.uygula(self.root,self.eski,self.tmp/'x'/'..'/'yeni-ad',self.yedek)
        self.assertEqual(r['notlar'],1)
        from notlar import oku
        self.assertEqual(oku(self.root/'vault','notes/a.md').proje,str(self.yeni))
        with self.assertRaises(tasi.TasiHatasi) as e:tasi.planla(self.root,self.yeni,self.yeni/'a'/'..'/'b')
        self.assertEqual(str(e.exception),'Yeni klasör eskinin altında olamaz.')

def yukle():
    l=importlib.machinery.SourceFileLoader('hafiza_cli',str(BIN/'hafiza'))
    m=importlib.util.module_from_spec(importlib.util.spec_from_loader('hafiza_cli',l))
    l.exec_module(m)
    return m

class KomutSinavi(Taban):
    def setUp(self):
        super().setUp()
        self.cli=yukle()
    def calis(self,*a):
        o,e=io.StringIO(),io.StringIO()
        with redirect_stdout(o),redirect_stderr(e):kod=self.cli.run(self.root,list(a))
        return kod,o.getvalue(),e.getvalue()
    def test_basari_cikti(self):
        self.kurulum()
        kod,o,e=self.calis('tasi',str(self.eski),str(self.yeni))
        self.assertEqual((kod,e),(0,''))
        self.assertTrue(o.startswith('Taşındı: 3 not, 1 karar, 1 öneri. Yedek: '))
        self.assertTrue(Path(o.split('Yedek: ')[1].strip()).is_file())
        self.assertEqual(Path(o.split('Yedek: ')[1].strip()).parent,self.root.parent/'yedekler')
    def test_kullanim_hatasi(self):
        self.assertEqual(self.calis('tasi','a'),(2,'','Kullanım: hafiza tasi <eski-yol> <yeni-yol>\n'))
    def test_tasi_hatasi_stderr(self):
        self.assertEqual(self.calis('tasi','goreli',str(self.yeni)),(2,'','Yollar mutlak olmalı.\n'))
    def test_donukken_yazmaz(self):
        kes.dondur(self.root)
        self.assertEqual(self.calis('tasi',str(self.eski),str(self.yeni)),(2,kes.DONDURMA_METNI+'\n',''))
    def test_tasinacak_kayit_yok(self):
        self.assertEqual(self.calis('tasi',str(self.eski),str(self.yeni)),(0,'Taşınacak kayıt yok.\n',''))
    def tearDown(self):
        shutil.rmtree(self.root.parent/'yedekler',True)

if __name__=='__main__':unittest.main()
