import importlib.util, sys, io, json, re, shutil, tempfile, unittest
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import araclar, ara, baglam, istemci, koru, kopru
def _yukle(ad):
    loader=SourceFileLoader(ad,str(BIN/'hafiza'))
    spec=importlib.util.spec_from_loader(ad,loader)
    m=importlib.util.module_from_spec(spec);loader.exec_module(m)
    return m
hafiza=_yukle('hafiza_modul_ara')

def ob(**k):
    return '---\n'+json.dumps(k,ensure_ascii=False)+'\n---\n'

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.root.mkdir(mode=0o700)
        self.home=self.tmp/'home'
        self.cwd=self.home/'is'/'proje'
        self.cwd.mkdir(parents=True)
        p=mock.patch.object(Path,'home',return_value=self.home)
        p.start();self.addCleanup(p.stop)
        istemci.engine(self.root,['init'])
        self.v=self.root/'vault'
    def yaz(self,ad,metin):
        p=self.v/'notes'/ad
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(metin,encoding='utf-8')
    def esitle(self):
        r=istemci.engine(self.root,['sync'])
        self.assertEqual(r['conflicts'],[])
    def ara(self,q,**k):
        return ara.ara(self.root,q,self.cwd,**k)

class Ara(Taban):
    def test_proje_notu_kesilmez(self):
        self.yaz('yakin.md',ob(kapsam='proje',proje=str(self.cwd))+'Uzun bir metin içinde yalnız bir kez parfüm geçer. '+'lorem ipsum dolor sit amet '*20)
        for i in range(10):
            self.yaz(f'uzak{i}.md',ob(kapsam='proje',proje=str(self.home/'baska'/'diger'))+'parfüm parfüm parfüm parfüm parfüm kuralı parfüm\n')
        self.esitle()
        motor=istemci.engine(self.root,['context','--list','--strip-fillers','--limit','32','parfüm'])
        self.assertEqual(len(motor['records']),11)
        self.assertNotEqual(motor['records'][0]['source'],'notes/yakin.md')  # motor sırası yakın notu öne almaz
        s=self.ara('parfüm')
        self.assertEqual(len(s),8)
        self.assertEqual(s[0]['kimlik'],'notes/yakin.md')
        self.assertTrue(all(x['etiket'] for x in s[1:]))
    def test_baska_proje_etiketli(self):
        self.yaz('a.md',ob(kapsam='proje',proje=str(self.home/'baska'/'diger'))+'parfüm kuralı\n')
        self.yaz('b.md',ob(kapsam='genel')+'parfüm genel kuralı\n')
        self.esitle()
        s={x['kimlik']:x for x in self.ara('parfüm')}
        self.assertEqual(s['notes/a.md']['etiket'],'başka proje: diger')
        self.assertIsNone(s['notes/b.md']['etiket'])
        self.assertEqual(set(s['notes/a.md']),{'kimlik','baslik','parca','etiket'})
    def test_arsiv_ayri(self):
        self.yaz('arsiv.md',ob(durum='arsiv',status='arsiv')+'parfüm eski not\n')
        self.yaz('emekli.md',ob(status='deprecated')+'parfüm emekli not\n')
        self.yaz('etkin.md',ob()+'parfüm etkin not\n')
        self.esitle()
        self.assertEqual([x['kimlik'] for x in self.ara('parfüm')],['notes/etkin.md'])
        self.assertEqual({x['kimlik'] for x in self.ara('parfüm',arsiv=True)},{'notes/arsiv.md','notes/emekli.md'})
    def test_baslik_not_basligi(self):
        self.yaz('x.md','# Kahve kuralı\n\nkahve sabah içilir\n')
        self.esitle()
        self.assertEqual(self.ara('kahve')[0]['baslik'],'Kahve kuralı')
    def test_hafiza_ara_bicimi(self):
        self.yaz('a.md',ob(kapsam='genel')+'parfüm notu\n')
        self.esitle()
        out=io.StringIO()
        with mock.patch.object(Path,'cwd',return_value=self.cwd),redirect_stdout(out):
            code=hafiza.run(self.root,['ara','parfüm'])
        self.assertEqual(code,0)
        rows=[json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(rows[0]['kimlik'],'notes/a.md')
        self.assertEqual(set(rows[0]),{'kimlik','baslik','parca','etiket'})
    def test_ara_arsiv_bayragi_arsiv_komutuyla_ayni(self):
        self.yaz('a.md',ob(durum='arsiv')+'parfüm eski\n')
        self.esitle()
        def kos(args):
            out=io.StringIO()
            with mock.patch.object(Path,'cwd',return_value=self.cwd),redirect_stdout(out):
                hafiza.run(self.root,args)
            return out.getvalue()
        self.assertEqual(kos(['ara','--arsiv','parfüm']),kos(['arsiv','parfüm']))
        self.assertIn('notes/a.md',kos(['arsiv','parfüm']))
    def test_bos_konu(self):
        for args in (['ara'],['arsiv'],['ara','--arsiv'],['ara','  ']):
            out=io.StringIO()
            with redirect_stdout(out):code=hafiza.run(self.root,args)
            self.assertEqual((code,out.getvalue()),(2,'Konu yaz.\n'))
    def test_tire_ile_baslayan_sorgu(self):
        self.assertIsInstance(self.ara('-x'),list)
    def test_motor_arguman(self):
        cagri=[]
        def motor(root,args,payload=None):
            cagri.append(args);return {'records':[],'project':None}
        ara.ara(self.root,'x y',self.cwd,motor=motor)
        ara.ara(self.root,'x',self.cwd,arsiv=True,motor=motor)
        self.assertEqual(cagri[0],['context','--list','--strip-fillers','--limit','32','--','x y'])
        self.assertEqual(cagri[1][:5],cagri[0][:5])
        self.assertEqual(cagri[1][-2:],['--','x'])
        self.assertIn(['--status','arsiv'],[cagri[1][i:i+2] for i in range(len(cagri[1])-1)])

class Tablo(unittest.TestCase):
    def test_tablo_tek_kaynak(self):
        self.assertEqual([t['name'] for t in kopru.TOOLS],list(araclar.adlar()))
        self.assertEqual(araclar.adlar(),('ara','arsiv_ara','oner','durdur'))
        desen=re.compile(r'''['"]oner['"]\s*,\s*['"]durdur['"]''')
        for p in [*BIN.glob('*.py'),BIN/'hafiza']:
            if p.name=='araclar.py':continue
            if p.name=='ayar.py':continue  # dondurulmuş eski kurucu; Görev 9 `kes` bu bloktan sonra yeni araç izinlerini ekler
            self.assertIsNone(desen.search(p.read_text()),p.name)
    def test_tablo_yardimcilari(self):
        self.assertEqual(araclar.oturum_isteyenler(),frozenset({'oner','durdur'}))
        with self.assertRaises(ValueError):araclar.bul('yok')
        self.assertEqual(araclar.bul('arsiv_ara').komut,'arsiv')
        self.assertEqual(araclar.hafiza_deseni(),r'hafiza\s+(?:oner|durdur)')
        ro={t['name']:t.get('annotations') for t in kopru.TOOLS}
        self.assertEqual(ro['ara'],{'readOnlyHint':True})
        self.assertEqual(ro['arsiv_ara'],{'readOnlyHint':True})
        self.assertIsNone(ro['oner']);self.assertIsNone(ro['durdur'])

class Kopru(unittest.TestCase):
    def test_kopru_okuma_dogrulamasiz(self):
        yasak=[mock.patch.object(baglam,n,mock.Mock(side_effect=AssertionError(n))) for n in ('verify_codex','_exchange','capture')]
        for p in yasak:p.start();self.addCleanup(p.stop)
        run=mock.Mock(return_value=mock.Mock(returncode=0,stdout='tamam\n'))
        with mock.patch.object(kopru.subprocess,'run',run):
            self.assertEqual(kopru.call(dict(name='arsiv_ara',arguments={'konu':'x'})),'tamam')
            kopru.call(dict(name='ara',arguments={'query':'y'}))
        self.assertEqual(run.call_args_list[0].args[0][-2:],['arsiv','x'])
        self.assertEqual(run.call_args_list[1].args[0][-2:],['ara','y'])
    def test_kopru_kayit_dogrulamali(self):
        ps={n:mock.Mock(return_value=r) for n,r in (('_parent',('codex',1)),('_source',(None,None)),('verify_codex',None),('capture',None))}
        for n,m in ps.items():
            p=mock.patch.object(baglam,n,m);p.start();self.addCleanup(p.stop)
        run=mock.Mock(return_value=mock.Mock(returncode=0,stdout='project\n'))
        with mock.patch.object(kopru.subprocess,'run',run):
            kopru.call(dict(name='oner',arguments=dict(text='a',rationale='b'),_meta=dict(threadId='t')))
        ps['verify_codex'].assert_called_once()
        ps['capture'].assert_called_once()
        self.assertEqual(run.call_args.args[0][-1],'oner')

class Baglam(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        for p in (mock.patch.object(baglam,'_RUN',self.tmp/'run'),
                  mock.patch.object(baglam,'_parent',return_value=('agy','123-456'))):
            p.start();self.addCleanup(p.stop)
    def test_baglam_oturum_araci(self):
        self.assertEqual(baglam.workspace_key('sid','oner').parent,self.tmp/'run')
        baglam.workspace_key('sid','durdur')
        for ad in ('ara','arsiv_ara','bilinmeyen'):
            with self.assertRaisesRegex(ValueError,'Oturum doğrulanamadı'):baglam.workspace_key('sid',ad)
        olay=dict(toolCall=dict(args=dict(ServerName='avenox',ToolName='arsiv_ara')))
        self.assertIsNone(baglam.bind_workspace(olay))
        self.assertFalse((self.tmp/'run').exists())

class Koru(unittest.TestCase):
    def kos(self,komut):
        olay=dict(tool_name='Bash',tool_input=dict(command=komut),cwd=str(Path.cwd()))
        out=io.StringIO()
        with mock.patch.object(baglam,'capture') as cap,mock.patch.object(sys,'argv',['koru.py','claude']),\
             mock.patch.object(sys,'stdin',io.StringIO(json.dumps(olay))),redirect_stdout(out):
            code=koru.main()
        self.assertEqual((code,out.getvalue()),(0,''))
        return cap
    def test_koru_deseni(self):
        self.kos("hafiza oner <<'JSON'\n{\"text\":\"a\",\"rationale\":\"b\"}\nJSON\n").assert_called_once()
        self.kos('hafiza durdur').assert_called_once()
        self.kos('hafiza arsiv x').assert_not_called()
        self.kos('hafiza ara x').assert_not_called()

if __name__=='__main__':unittest.main()
