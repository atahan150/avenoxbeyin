import sys, json, shutil, tempfile, unittest
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import istemci, havuz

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
        self.yaz_not('d.md',yok,durum='arsiv',alt='archive')
        self.assertEqual(havuz.klasorsuz(self.root),{yok:2})

if __name__=='__main__':unittest.main()
