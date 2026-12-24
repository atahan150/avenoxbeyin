import importlib.util, sys, io, json, shutil, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from importlib.machinery import SourceFileLoader
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import kes, kopru
def _yukle(ad):
    loader=SourceFileLoader(ad,str(BIN/'hafiza'))
    spec=importlib.util.spec_from_loader(ad,loader)
    m=importlib.util.module_from_spec(spec);loader.exec_module(m)
    return m
hafiza=_yukle('hafiza_modul')

class Taban(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve()
        self.root.chmod(0o700)
        self.addCleanup(shutil.rmtree,self.root,True)
    def oner(self,get,man):
        out=io.StringIO()
        with mock.patch.object(sys,'stdin',mock.Mock(buffer=io.BytesIO(json.dumps(dict(text='a',rationale='b')).encode()))),\
             mock.patch('baglam.get',get),mock.patch.object(hafiza,'manage',man),redirect_stdout(out):
            code=hafiza.run(self.root,['oner'])
        return code,out.getvalue()

class Dondurma(Taban):
    def test_oner_donukken_kayit_yapmaz(self):
        kes.dondur(self.root)
        self.assertTrue(kes.donuk(self.root))
        get=mock.Mock(side_effect=AssertionError);man=mock.Mock(side_effect=AssertionError)
        code,out=self.oner(get,man)
        self.assertEqual(code,2)
        self.assertEqual(out,kes.DONDURMA_METNI+'\n')
        get.assert_not_called();man.assert_not_called()
    def test_coz_sonrasi_manage_cagrilir(self):
        kes.dondur(self.root);kes.coz(self.root);kes.coz(self.root)
        self.assertFalse(kes.donuk(self.root))
        man=mock.Mock(return_value='project')
        code,out=self.oner(mock.Mock(return_value=('s',['h'])),man)
        self.assertEqual(code,0);man.assert_called_once()
    def test_kilitsiz_eski_akis(self):
        get=mock.Mock(return_value=('s',['h']));man=mock.Mock(return_value='project')
        code,out=self.oner(get,man)
        self.assertEqual((code,out),(0,'project\n'))
        get.assert_called_once();man.assert_called_once()
    def test_gerekce_ikinci_satir(self):
        def man(root,human,proposal,ayrinti=None):
            ayrinti['gerekce']='Dayanak var.\nİkinci satır.';return 'suggestion'
        code,out=self.oner(mock.Mock(return_value=('s',['h'])),man)
        self.assertEqual((code,out),(0,'suggestion\nGerekçe: Dayanak var. İkinci satır.\n'))
    def test_gerekce_yoksa_tek_satir(self):
        def man(root,human,proposal,ayrinti=None):
            ayrinti['gerekce']='  ';return 'project'
        code,out=self.oner(mock.Mock(return_value=('s',['h'])),man)
        self.assertEqual((code,out),(0,'project\n'))
    def test_kilit_icerigi_iso_zaman(self):
        kes.dondur(self.root)
        from datetime import datetime
        datetime.fromisoformat((self.root/'state/tasima.lock').read_text().strip())

class OneriHatasi(Taban):
    def test_oner_oturum_hatasi_stderr_ve_cikis_2(self):
        import baglam
        err=io.StringIO()
        get=mock.Mock(side_effect=baglam.OturumHatasi(baglam.NEDEN['kapali']))
        with mock.patch.object(sys,'stderr',err):
            code,out=self.oner(get,mock.Mock(side_effect=AssertionError))
        self.assertEqual((code,out),(2,''))
        self.assertEqual(err.getvalue(),'Hafıza önerisi kaydedilmedi: Bu oturumda kayıt kapalı. Başarılı sayma.\n')

class Kopru(unittest.TestCase):
    def patches(self):
        return [mock.patch.object(kopru.baglam,n,mock.Mock(return_value=r)) for n,r in
            (('_parent',('codex',1)),('_source',(None,None)),('verify_codex',None),('capture',None))]
    def cagri(self,rc,out,err=''):
        ps=self.patches()
        for p in ps:p.start();self.addCleanup(p.stop)
        run=mock.Mock(return_value=mock.Mock(returncode=rc,stdout=out,stderr=err))
        with mock.patch.object(kopru.subprocess,'run',run):
            return kopru.call(dict(name='oner',arguments=dict(text='a',rationale='b'),_meta=dict(threadId='t')))
    def test_kopru_gerekce_satirini_tasir(self):
        self.assertEqual(self.cagri(0,'suggestion\nGerekçe: Dayanak var.\n'),'suggestion\nGerekçe: Dayanak var.')
    def test_kopru_dondurma_metni(self):
        with self.assertRaises(kopru.Donuk) as c:self.cagri(2,kes.DONDURMA_METNI+'\n')
        self.assertEqual(str(c.exception),kes.DONDURMA_METNI)
        with mock.patch.object(kopru,'call',side_effect=kopru.Donuk(kes.DONDURMA_METNI)),\
             mock.patch.object(kopru,'read',lambda r:json.loads(r)),\
             mock.patch.object(sys,'stdin',mock.Mock(buffer=[b'{"id":1,"method":"notifications/initialized"}\n'.replace(b'"id":1,',b''),
                 b'{"id":2,"method":"tools/call","params":{}}\n'])):
            out=io.StringIO()
            with redirect_stdout(out):kopru.main()
        r=json.loads(out.getvalue())['result']
        self.assertTrue(r['isError']);self.assertEqual(r['content'][0]['text'],kes.DONDURMA_METNI)
    def test_kopru_sebebi_tasir(self):
        satir='Hafıza önerisi kaydedilmedi: Bu oturumda kayıt kapalı. Başarılı sayma.'
        with self.assertRaises(kopru.Sebep) as c:self.cagri(2,'',satir+'\n')
        self.assertEqual(str(c.exception),satir)
        with mock.patch.object(kopru,'call',side_effect=kopru.Sebep(satir)),\
             mock.patch.object(kopru,'read',lambda r:json.loads(r)),\
             mock.patch.object(sys,'stdin',mock.Mock(buffer=[b'{"method":"notifications/initialized"}\n',
                 b'{"id":2,"method":"tools/call","params":{}}\n'])):
            out=io.StringIO()
            with redirect_stdout(out):kopru.main()
        r=json.loads(out.getvalue())['result']
        self.assertTrue(r['isError']);self.assertEqual(r['content'][0]['text'],satir)
    def test_baska_hata_degismez(self):
        with self.assertRaises(ValueError):self.cagri(2,'baska\n')
