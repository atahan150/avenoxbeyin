import sys, io, json, shutil, tempfile, unittest, importlib.machinery, importlib.util
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import istemci, havuz, kes

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.root.mkdir(mode=0o700)
        istemci.engine(self.root,['init'])
    def satir(self,**k):
        r=dict(scope='project',text='Örnek öneri metni',reason='r',load='arandiginda',ozet='-',title='Örnek başlık',project='aaaa',proje=str(self.tmp/'p1'),time=1000)
        r.update(k)
        r={a:b for a,b in r.items() if b is not None}
        with (self.root/'pool.jsonl').open('a') as f:f.write(json.dumps(r,ensure_ascii=False)+'\n')
        return havuz.kimlik(r)
    def yaz_not(self,ad,proje,durum='etkin',alt='notes'):
        p=self.root/'vault'/alt/ad
        p.parent.mkdir(parents=True,exist_ok=True)
        meta=dict(title=ad,kapsam='proje',yukle='arandiginda',proje=proje,durum=durum)
        p.write_text('---\n'+json.dumps(meta,ensure_ascii=False)+'\n---\n# '+ad+'\n\nmetin\n',encoding='utf-8')

class HavuzSinavi(Taban):
    def test_kimlik_tasimadan_bagimsiz(self):
        a=havuz.kimlik(dict(time=5,text='x',project='a',proje='/a'))
        b=havuz.kimlik(dict(time=5,text='x',project='b',proje='/b'))
        self.assertEqual(a,b)
    def test_bekleyenler_butun_projeler(self):
        a=self.satir(project='aaaa',text='bir');b=self.satir(project='bbbb',text='iki')
        self.assertEqual({r['id'] for r in havuz.bekleyenler(self.root)},{a,b})
    def test_ret_ve_ikinci_karar(self):
        i=self.satir()
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.ret(self.root,i,'  ')
        self.assertEqual(str(e.exception),'Gerekçe boş olamaz.')
        havuz.ret(self.root,i,'gerekçe')
        self.assertEqual(havuz.bekleyenler(self.root),[])
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.ret(self.root,i,'yine')
        self.assertEqual(str(e.exception),'Bu öneri için zaten karar verilmiş.')
    def test_ilk_karar_gecerli(self):
        i=self.satir()
        havuz.ret(self.root,i,'ilk')
        with (self.root/'pool-kararlar.jsonl').open('a') as f:f.write(json.dumps(dict(id=i,outcome='kabul',reason='genel',time=9))+'\n')
        self.assertEqual(havuz.kararlar(self.root)[i]['outcome'],'ret')
    def test_kabul_genel_not_yazar(self):
        i=self.satir(title='Kabul başlığı')
        ref=havuz.kabul(self.root,i,'genel')
        self.assertEqual(ref,'notes/Kabul başlığı.md')
        import notlar
        n=next(x for x in notlar.tara(self.root/'vault') if x.kimlik==ref)
        self.assertEqual(n.kapsam,'genel');self.assertEqual(n.yukle,'arandiginda')
        son=json.loads((self.root/'audit.jsonl').read_text().splitlines()[-1])
        self.assertEqual(son['outcome'],'oneri-kabul')
        self.assertEqual(havuz.kararlar(self.root)[i]['ref'],ref)
    def test_kabul_yarim_kalan_tekrar(self):
        i=self.satir(title='Yarım başlık')
        with mock.patch.object(havuz,'_ekle',side_effect=OSError):
            with self.assertRaises(OSError):havuz.kabul(self.root,i,'genel')
        self.assertEqual(len(havuz.bekleyenler(self.root)),1)
        ref=havuz.kabul(self.root,i,'genel')
        self.assertEqual(ref,'notes/Yarım başlık.md')
        self.assertEqual(sorted(p.name for p in (self.root/'vault/notes').glob('*.md')),['Yarım başlık.md'])
        satirlar=[json.loads(x) for x in (self.root/'audit.jsonl').read_text().splitlines()]
        self.assertEqual(len([a for a in satirlar if a['outcome']=='oneri-kabul']),1)
        self.assertEqual(havuz.kararlar(self.root)[i]['ref'],ref)
    def test_kabul_proje(self):
        yol=str(self.tmp/'p1')
        i=self.satir(proje=yol)
        ref=havuz.kabul(self.root,i,'proje')
        import notlar
        n=next(x for x in notlar.tara(self.root/'vault') if x.kimlik==ref)
        self.assertEqual(n.proje,yol)
    def test_basliksiz_ve_projesiz(self):
        i=self.satir(title=None)
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.kabul(self.root,i,'genel')
        self.assertEqual(str(e.exception),'Başlıksız eski öneri kabul edilemez; yalnız reddedilebilir.')
        j=self.satir(proje=None,text='başka',time=2000)
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.kabul(self.root,j,'proje')
        self.assertEqual(str(e.exception),'Proje yolu bilinmeyen öneri proje kapsamıyla kabul edilemez.')
    def test_bilinmeyen_kimlik(self):
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.kabul(self.root,'yok12345','genel')
        self.assertEqual(str(e.exception),'Öneri bulunamadı.')
    def test_gecersiz_kapsam(self):
        i=self.satir()
        with self.assertRaises(havuz.HavuzHatasi) as e:havuz.kabul(self.root,i,'x')
        self.assertEqual(str(e.exception),'Kapsam proje ya da genel olmalı.')
    def test_klasorsuz(self):
        var=self.tmp/'var';var.mkdir()
        yok=str(self.tmp/'yok')
        self.yaz_not('a.md',str(var));self.yaz_not('b.md',yok);self.yaz_not('c.md',yok)
        self.yaz_not('d.md',yok,durum='arsiv')
        self.assertEqual(havuz.klasorsuz(self.root),{yok:2})

def yukle():
    l=importlib.machinery.SourceFileLoader('hafiza_cli',str(BIN/'hafiza'))
    m=importlib.util.module_from_spec(importlib.util.spec_from_loader('hafiza_cli',l))
    l.exec_module(m)
    return m

class KomutSinavi(Taban):
    def setUp(self):
        super().setUp()
        self.cli=yukle()
        for p in (mock.patch.object(Path,'home',return_value=self.tmp/'home'),mock.patch.object(Path,'cwd',return_value=self.tmp)):
            p.start();self.addCleanup(p.stop)
    def calis(self,*a):
        o,e=io.StringIO(),io.StringIO()
        with redirect_stdout(o),redirect_stderr(e):kod=self.cli.run(self.root,list(a))
        return kod,o.getvalue(),e.getvalue()
    def test_oneriler_bekleyen_ve_hepsi(self):
        self.assertEqual(self.calis('oneriler'),(0,'Bekleyen öneri yok.\n',''))
        a=self.satir(text='bir',title='Bir başlık');b=self.satir(text='iki',title='İki başlık',proje=None,time=2000)
        havuz.ret(self.root,a,'olmaz')
        kod,o,_=self.calis('oneriler')
        self.assertEqual(kod,0);self.assertIn(b,o);self.assertNotIn(a,o)
        self.assertIn('proje bilinmiyor bekliyor İki başlık — r',o)
        self.assertIn('\n  iki\n',o)
        uzun=self.satir(text='u'*200,title='Uzun',time=3000)
        o=self.calis('oneriler')[1]
        self.assertIn('\n  '+'u'*120+'…\n',o);self.assertNotIn('u'*121,o)
        o=self.calis('oneriler','--hepsi')[1]
        self.assertIn(f'{a} ',o);self.assertIn(' ret Bir başlık — r',o);self.assertIn(' bekliyor ',o)
    def test_ret_komutu(self):
        i=self.satir()
        self.assertEqual(self.calis('oneri-ret',i,'uygun','değil'),(0,f'Reddedildi: {i}\n',''))
        self.assertEqual(havuz.kararlar(self.root)[i]['reason'],'uygun değil')
    def test_kabul_komutu(self):
        i=self.satir(title='Komut başlığı')
        self.assertEqual(self.calis('oneri-kabul',i,'genel'),(0,f'Kabul edildi: {i} → notes/Komut başlığı.md\n',''))
    def test_havuz_hatasi_stderr(self):
        self.assertEqual(self.calis('oneri-kabul','yok12345','genel'),(2,'','Öneri bulunamadı.\n'))
    def test_kullanim(self):
        self.assertEqual(self.calis('oneri-ret','abc'),(2,'','Kullanım: hafiza oneri-ret <kimlik> <gerekçe>\n'))
        self.assertEqual(self.calis('oneri-kabul','abc'),(2,'','Kullanım: hafiza oneri-kabul <kimlik> proje|genel\n'))
        self.assertEqual(self.calis('oneri-kabul','abc','genel','x')[0],2)
    def test_dondurma(self):
        i=self.satir()
        kes.dondur(self.root)
        self.addCleanup(kes.coz,self.root)
        for a in (('oneri-ret',i,'g'),('oneri-kabul',i,'genel')):
            self.assertEqual(self.calis(*a),(2,kes.DONDURMA_METNI+'\n',''))
        self.assertFalse((self.root/'pool-kararlar.jsonl').exists())
    def test_durum_klasorsuz(self):
        yok=str(self.tmp/'yok')
        self.yaz_not('a.md',yok);self.yaz_not('b.md',yok)
        kod,o,_=self.calis('durum')
        self.assertEqual(kod,0)
        satirlar=o.splitlines()
        self.assertTrue(satirlar[0].startswith('Avenox | Opus'))
        self.assertEqual(satirlar[1:],['Klasörü bulunamayan notlar:',f'  {yok}: 2'])
        self.assertEqual(len(self.calis('durum')[1].splitlines()),3)

if __name__=='__main__':unittest.main()
