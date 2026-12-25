import sys, io, json, fcntl, shutil, tempfile, unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import aktar, istemci, kes, notlar

KLASOR='-home-u-proj'
SAHTE_ANAHTAR='sk-'+'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8'

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.hedef=self.tmp/'bekci'
        self.hedef.mkdir(mode=0o700)
        istemci.engine(self.hedef,['init'])
        self.fs=self.tmp/'fs'
        self.proje=self.fs/'home/u/proj'
        self.proje.mkdir(parents=True)
        self.yedek=self.tmp/'yedekler'
    def yaz(self,goreli,ob,govde='# T\n\nmetin\n',yaml=False):
        p=self.hedef/'vault'/goreli
        p.parent.mkdir(parents=True,exist_ok=True)
        if yaml:
            on='\n'.join(f'{k}: {v}' for k,v in ob.items())
        else:on=json.dumps(ob,ensure_ascii=False)
        p.write_text('---\n'+on+'\n---\n'+govde,encoding='utf-8')
        return p
    def genel(self,goreli,**ek):
        return self.yaz(goreli,dict(dict(title=goreli,kapsam='genel',yukle='arandiginda',durum='etkin'),**ek))
    def kurulum(self):
        self.genel(f'notes/claude/{KLASOR}/a.md')
        self.yaz(f'notes/claude/{KLASOR}/y.md',dict(title='y',kapsam='genel',yukle='her-zaman',durum='etkin'),yaml=True)
        self.yaz(f'arsiv/claude/{KLASOR}/c.md',dict(title='c',kapsam='genel',yukle='arandiginda',durum='arsiv'))
        # seçilmeyecekler
        self.yaz(f'notes/claude/{KLASOR}/p.md',dict(title='p',kapsam='proje',proje='/baska',yukle='arandiginda',durum='etkin'))
        self.yaz(f'notes/claude/{KLASOR}/g.md',dict(title='g',kapsam='genel',proje='/baska',yukle='arandiginda',durum='etkin'))
        self.genel('notes/claude/-home-u-diger/d.md')
        self.genel(f'notes/claude/{KLASOR}/alt/e.md')
        self.genel('notes/w.md')
        istemci.engine(self.hedef,['sync'],timeout=600)
    def bagla(self,**kw):
        return aktar.bagla(self.hedef,KLASOR,self.proje,self.yedek,kok=self.fs,**kw)
    def dosyalar(self):
        return {str(p.relative_to(self.hedef/'vault')):p.read_bytes() for p in (self.hedef/'vault').rglob('*.md')}
    def snapshot(self):
        return {str(p.relative_to(self.hedef)):p.read_bytes() for p in sorted(self.hedef.rglob('*'))
                if p.is_file() and p.name not in ('write.lock','commit.lock')}
    def oku(self,kimlik):return notlar.oku(self.hedef/'vault',kimlik)

SECILEN=[f'notes/claude/{KLASOR}/a.md',f'notes/claude/{KLASOR}/y.md',f'arsiv/claude/{KLASOR}/c.md']

class BaglaSinavi(Taban):
    def test_kuru_hicbir_sey_yazmaz_ve_dogru_notlari_listeler(self):
        self.kurulum()
        once=self.snapshot()
        r=self.bagla()
        self.assertEqual(sorted(r['notlar']),sorted(SECILEN))
        self.assertIsNone(r['yedek'])
        self.assertEqual(self.snapshot(),once)
        self.assertFalse(self.yedek.exists())
    def test_uygula_yalniz_kapsam_ve_projeyi_degistirir(self):
        self.kurulum()
        once=self.dosyalar()
        r=self.bagla(uygula=True)
        self.assertEqual(sorted(r['notlar']),sorted(SECILEN))
        self.assertTrue(Path(r['yedek']).is_file())
        for k in SECILEN:
            n=self.oku(k)
            self.assertEqual((n.kapsam,n.proje),('proje',str(self.proje)))
        self.assertEqual(self.oku(SECILEN[1]).yukle,'her-zaman')
        self.assertEqual(self.oku(SECILEN[0]).yukle,'arandiginda')
        self.assertEqual(self.oku(SECILEN[2]).durum,'arsiv')
        simdi=self.dosyalar()
        for k,v in once.items():
            if k not in SECILEN:self.assertEqual(simdi[k],v,k)
    def test_secilecek_not_yok(self):
        self.genel('notes/w.md')
        istemci.engine(self.hedef,['sync'],timeout=600)
        r=self.bagla(uygula=True)
        self.assertEqual(r,dict(notlar=[],yedek=None))
        self.assertFalse(self.yedek.exists())
    def test_cozucu_uyusmazligi_reddeder(self):
        self.kurulum()
        baska=self.fs/'home/u/baska';baska.mkdir(parents=True)
        once=self.snapshot()
        with self.assertRaises(aktar.BaglaHatasi):
            aktar.bagla(self.hedef,KLASOR,baska,self.yedek,uygula=True,kok=self.fs)
        self.assertEqual(self.snapshot(),once)
        self.assertFalse(self.yedek.exists())
    def test_onkosullar(self):
        self.kurulum()
        for klasor,proje in (('home-u-proj',self.proje),('-home/u-proj',self.proje),(KLASOR,Path('goreli')),(KLASOR,self.fs/'yok')):
            with self.subTest(klasor=klasor,proje=str(proje)):
                with self.assertRaises(aktar.BaglaHatasi):
                    aktar.bagla(self.hedef,klasor,proje,self.yedek,uygula=True,kok=self.fs)
    def test_donukken_reddeder(self):
        self.kurulum()
        kes.dondur(self.hedef)
        with self.assertRaises(aktar.BaglaHatasi) as e:self.bagla(uygula=True)
        self.assertEqual(str(e.exception),kes.DONDURMA_METNI)
    def test_sir_varsa_hic_yazmaz(self):
        self.kurulum()
        self.yaz(f'notes/claude/{KLASOR}/s.md',dict(title='s',kapsam='genel',yukle='arandiginda',durum='etkin'),govde='anahtar '+SAHTE_ANAHTAR+'\n')
        once=self.snapshot()
        with self.assertRaises(aktar.BaglaHatasi) as e:self.bagla(uygula=True)
        self.assertIn('hiçbir şey yazılmadı',str(e.exception))
        self.assertNotIn(SAHTE_ANAHTAR,str(e.exception))
        self.assertEqual(self.snapshot(),once)
    def test_motor_hatasinda_yedekten_geri_yuklenir(self):
        self.kurulum()
        once=self.dosyalar()
        gercek=istemci.engine;sayac=[0]
        def f(root,args,payload=None,timeout=25):
            if args[0]=='note-edit':
                sayac[0]+=1
                if sayac[0]==2:raise RuntimeError('x')
            return gercek(root,args,payload,timeout)
        with mock.patch.object(istemci,'engine',f):
            with self.assertRaises(aktar.BaglaHatasi) as e:self.bagla(uygula=True)
        self.assertIn('her şey yedekten geri yüklendi. Yedek: '+str(self.yedek),str(e.exception))
        self.assertEqual(self.dosyalar(),once)
    def test_sync_cakismasinda_geri_yuklenir(self):
        self.kurulum()
        once=self.dosyalar()
        gercek=istemci.engine
        def f(root,args,payload=None,timeout=25):
            if args[0]=='sync':return dict(status='succeeded',conflicts=['x'])
            return gercek(root,args,payload,timeout)
        with mock.patch.object(istemci,'engine',f):
            with self.assertRaises(aktar.BaglaHatasi):self.bagla(uygula=True)
        self.assertEqual(self.dosyalar(),once)
    def test_bagla_geri_yedekten_yukler(self):
        self.kurulum()
        once=self.dosyalar()
        r=self.bagla(uygula=True)
        self.assertNotEqual(self.dosyalar(),once)
        aktar.bagla_geri(self.hedef,Path(r['yedek']))
        self.assertEqual(self.dosyalar(),once)
        with self.assertRaises(aktar.BaglaHatasi):aktar.bagla_geri(self.hedef,self.tmp/'yok.tar.gz')
    def test_yerinde_arsivlenen_ve_arsiv_klasorundeki_etkin_not_secilir(self):
        self.yaz(f'notes/claude/{KLASOR}/z.md',dict(title='z',kapsam='genel',yukle='arandiginda',durum='arsiv'))
        self.genel(f'arsiv/claude/{KLASOR}/e.md')
        istemci.engine(self.hedef,['sync'],timeout=600)
        r=self.bagla(uygula=True)
        self.assertEqual(sorted(r['notlar']),sorted([f'notes/claude/{KLASOR}/z.md',f'arsiv/claude/{KLASOR}/e.md']))
        z=self.oku(f'notes/claude/{KLASOR}/z.md')
        self.assertEqual((z.kapsam,z.proje,z.durum),('proje',str(self.proje),'arsiv'))
        self.assertEqual(self.oku(f'arsiv/claude/{KLASOR}/e.md').kapsam,'proje')
    def test_bozuk_on_bilgi_basa_birakir(self):
        self.kurulum()
        (self.hedef/'vault'/f'notes/claude/{KLASOR}/bos.md').write_text('',encoding='utf-8')
        once=self.snapshot()
        with self.assertRaises(aktar.BaglaHatasi) as e:self.bagla(uygula=True)
        self.assertIn(f'notes/claude/{KLASOR}/bos.md',str(e.exception))
        self.assertEqual(self.snapshot(),once)
        self.assertFalse(self.yedek.exists())
    def test_kilit_icinde_donukluk_yeniden_denetlenir(self):
        self.kurulum()
        once=self.snapshot()
        with mock.patch.object(kes,'donuk',side_effect=[False,True]):
            with self.assertRaises(aktar.BaglaHatasi) as e:self.bagla(uygula=True)
        self.assertEqual(str(e.exception),kes.DONDURMA_METNI)
        self.assertEqual(self.snapshot(),once)
        yedek=self.tmp/'y.tar.gz';yedek.write_bytes(b'x')
        with mock.patch.object(kes,'donuk',side_effect=[False,True]):
            with self.assertRaises(aktar.BaglaHatasi) as e:aktar.bagla_geri(self.hedef,yedek)
        self.assertEqual(str(e.exception),kes.DONDURMA_METNI)
    def test_bagla_geri_hatali_yedek_bagla_hatasi(self):
        y=self.tmp/'bozuk.tar.gz';y.write_bytes(b'bozuk')
        with self.assertRaises(aktar.BaglaHatasi):aktar.bagla_geri(self.hedef,y)


class KomutSinavi(Taban):
    def calis(self,*a):
        o,e=io.StringIO(),io.StringIO()
        with redirect_stdout(o),redirect_stderr(e),mock.patch.object(aktar.ae,'klasor_yolu',return_value=self.proje.resolve()):
            kod=aktar.main(list(a))
        return kod,o.getvalue(),e.getvalue()
    def test_kuru_uygula_geri(self):
        self.kurulum()
        once=self.dosyalar()
        h=['--hedef',str(self.hedef),'--yedek-dizini',str(self.yedek)]
        kod,o,e=self.calis('bagla',KLASOR,str(self.proje),*h)
        self.assertEqual((kod,e),(0,''))
        self.assertIn('Bağlanacak 3 not',o)
        self.assertEqual(self.dosyalar(),once)
        kod,o,e=self.calis('bagla',KLASOR,str(self.proje),'--uygula',*h)
        self.assertEqual((kod,e),(0,''))
        self.assertTrue(o.startswith('Bağlandı: 3 not. Yedek: '))
        yedek=o.split('Yedek: ')[1].strip()
        kod,o,e=self.calis('bagla-geri',yedek,'--hedef',str(self.hedef))
        self.assertEqual((kod,e),(0,''))
        self.assertEqual(self.dosyalar(),once)
    def test_kilit_baska_surecte_traceback_yok(self):
        self.kurulum()
        h=['--hedef',str(self.hedef),'--yedek-dizini',str(self.yedek)]
        with (self.hedef/'write.lock').open('a') as l:
            fcntl.flock(l,fcntl.LOCK_EX)
            kod,o,e=self.calis('bagla',KLASOR,str(self.proje),'--uygula',*h)
        self.assertEqual((kod,o),(1,''));self.assertIn('write.lock',e)
    def test_esittir_bicimi_ve_acik_ayirici(self):
        self.kurulum()
        kod,o,e=self.calis('bagla',KLASOR,str(self.proje),'--hedef='+str(self.hedef),'--yedek-dizini='+str(self.yedek))
        self.assertEqual((kod,e),(0,''));self.assertIn('Bağlanacak 3 not',o)
        kod,o,e=self.calis('bagla','--hedef',str(self.hedef),'--',KLASOR,str(self.proje))
        self.assertEqual((kod,e),(0,''));self.assertIn('Bağlanacak 3 not',o)
    def test_bagla_argv(self):
        self.assertEqual(aktar._bagla_argv(['bagla','--hedef=/x','-k','/p','--uygula']),['bagla','--hedef=/x','--uygula','--','-k','/p'])
        self.assertEqual(aktar._bagla_argv(['bagla','--','-k','--uygula']),['bagla','--','-k','--uygula'])
    def test_not_yok_ve_hata(self):
        h=['--hedef',str(self.hedef),'--yedek-dizini',str(self.yedek)]
        self.assertEqual(self.calis('bagla',KLASOR,str(self.proje),'--uygula',*h),(0,'Bağlanacak not yok.\n',''))
        kod,o,e=self.calis('bagla','yanlis',str(self.proje),*h)
        self.assertEqual((kod,o),(1,''))
        self.assertTrue(e)

if __name__=='__main__':unittest.main()
