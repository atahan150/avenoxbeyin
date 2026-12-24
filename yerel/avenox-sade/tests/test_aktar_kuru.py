import sys, os, re, json, shutil, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import kes, aktar, istemci

SAHTE_ANAHTAR='sk-'+'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8'
ESKI=1767225600.0  # 2026-01-01
PROJE='-home-u-proj'
YOK='-home-u-yok'

class Taban(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.root,True)
        self.claude=self.root/'claude';self.kasa=self.root/'kasa';self.hedef=self.root/'bekci';self.rapor=self.root/'rapor'
        self.claude.mkdir();self.kasa.mkdir();self.hedef.mkdir()
        (self.root/'home').mkdir()
        p=mock.patch.object(Path,'home',return_value=self.root/'home')
        p.start();self.addCleanup(p.stop)
        # kuru modele hiç gitmez: model komutu kurulursa test patlar
        m=mock.patch.object(istemci,'command',side_effect=AssertionError('model çağrıldı'))
        m.start();self.addCleanup(m.stop)
        kes.dondur(self.hedef)
        self.k=aktar.Kaynaklar(self.claude,self.kasa)
    def yaz(self,yol,metin):
        yol=Path(yol);yol.parent.mkdir(parents=True,exist_ok=True)
        yol.write_text(metin,encoding='utf-8');return yol
    def claude_not(self,klasor,ad,metin,eski=True):
        f=self.yaz(self.claude/klasor/'memory'/ad,metin)
        if eski:os.utime(f,(ESKI,ESKI))
        return f
    def kuru(self,parti='t1'):
        motor=mock.patch.object(aktar.istemci,'engine',side_effect=AssertionError('motor çağrıldı'))
        with motor:
            return aktar.kuru(self.k,self.hedef,self.rapor,parti,kok=self.root/'fs')
    def plan(self,parti='t1'):
        return json.loads((self.hedef/('state/aktarim-%s-plan.json'%parti)).read_text(encoding='utf-8'))
    def bolumler(self,yol):
        b={};ad=None
        for s in Path(yol).read_text(encoding='utf-8').splitlines():
            if s.startswith('## '):ad=s[3:];b[ad]=[]
            elif ad is not None:b[ad].append(s)
        return b
    def bolum(self,yol,on):
        return next(v for k,v in self.bolumler(yol).items() if k.startswith(on))
    def klasorler(self):
        """Biri proje dizinine çözülen, biri çözülmeyen iki Claude klasörü; uydurma içerik."""
        (self.root/'fs/home/u/proj').mkdir(parents=True,exist_ok=True)
        self.claude_not(PROJE,'a.md','---\nname: Ayar A\ndescription: yaml açıklaması A\ntype: feedback\n---\nGövde A\n')
        self.claude_not(PROJE,'b.md','---\nname: Ayar B\ndescription: yaml   açıklaması   B  \n---\nGövde B\n')
        self.claude_not(PROJE,'c.md','Başlıksız ilk paragraf   burada.\nikinci satır\n\nikinci paragraf\n')
        self.claude_not(PROJE,'d.md','---\nname: Aynı\n---\nbir\n')
        self.claude_not(PROJE,'e.md','---\nname: Aynı\n---\niki\n')
        self.claude_not(PROJE,'s.md','---\nname: Sırlı\n---\nanahtar '+SAHTE_ANAHTAR+' son\n')
        self.claude_not(PROJE,'MEMORY.md','- [Fihrist Başlığı A](a.md) — fihristten özet A\n- [D](d.md) - dd\n- [Sıfır](./sifir.md):\n')
        self.claude_not(YOK,'y.md','---\nname: Yetim\ndescription: yetim açıklaması\n---\nyetim gövdesi\n')
        self.claude_not(YOK,'MEMORY.md','- [Yetim Başlık](y.md) :  ***yetim özet***\n')

class Giris(Taban):
    def test_hedef_doluysa_durur(self):
        self.yaz(self.hedef/'vault/knowledge/concepts/x.md','x')
        with self.assertRaises(aktar.HedefDoluHatasi) as c:self.kuru()
        self.assertIn('knowledge/concepts/x.md',str(c.exception))
        self.assertFalse(self.rapor.exists())
    def test_dondurma_yoksa_durur(self):
        kes.coz(self.hedef)
        with self.assertRaises(aktar.DondurmaYokHatasi):self.kuru()
    def test_rapor_var_durur(self):
        self.claude_not('-p','a.md','x')
        self.kuru()
        with self.assertRaises(aktar.RaporVarHatasi):self.kuru()

class Karar(Taban):
    def test_model_ve_motor_cagrilmaz(self):
        self.klasorler()
        self.yaz(self.kasa/'wiki/w.md','---\ntitle: W\n---\nbal arısı\n')
        self.kuru()  # model/motor çağrılırsa Taban.kuru'daki AssertionError patlatır
        self.assertFalse(hasattr(aktar,'am'))
    def test_claude_notu_ekle_ve_alanlar(self):
        self.klasorler();self.kuru()
        o=self.plan()['ogeler']
        a=o[PROJE+'/a.md']
        self.assertEqual((a['karar'],a['yukle'],a['kapsam'],a['proje']),('ekle','her-zaman','proje',str(self.root/'fs/home/u/proj')))
        self.assertEqual((a['baslik'],a['ozet']),('Fihrist Başlığı A','fihristten özet A'))
        y=o[YOK+'/y.md']
        self.assertEqual((y['karar'],y['yukle'],y['kapsam'],y['proje']),('ekle','arandiginda','genel',None))
        self.assertEqual((y['baslik'],y['ozet']),('Yetim Başlık','***yetim özet***'))
    def test_baslik_ve_ozet_yedekleri(self):
        self.klasorler();self.kuru()
        o=self.plan()['ogeler']
        b=o[PROJE+'/b.md'];self.assertEqual((b['baslik'],b['ozet']),('Ayar B','yaml açıklaması B'))
        c=o[PROJE+'/c.md'];self.assertEqual((c['baslik'],c['ozet']),('c','Başlıksız ilk paragraf burada. ikinci satır'))
        d=o[PROJE+'/d.md'];self.assertEqual((d['baslik'],d['ozet']),('D','dd'))
        e=o[PROJE+'/e.md'];self.assertEqual((e['baslik'],e['ozet']),('Aynı','iki'))
    def test_ozet_120_kelime_siniri(self):
        (self.root/'fs/home/u/proj').mkdir(parents=True)
        uzun=' '.join('kelime%02d'%i for i in range(40))
        self.claude_not(PROJE,'u.md','---\nname: U\ndescription: %s\n---\ng\n'%uzun)
        self.claude_not(PROJE,'t.md','---\nname: T\n---\n'+'x'*300+'\n')
        self.claude_not(PROJE,'k.md','---\nname: K\ndescription: '+'k'*119+' z\n---\ng\n')
        self.kuru()
        o=self.plan()['ogeler']
        u=o[PROJE+'/u.md']['ozet']
        self.assertLessEqual(len(u),120);self.assertTrue(u.endswith('…'))
        self.assertTrue(uzun.startswith(u[:-1]) and uzun[len(u)-1]==' ')
        t=o[PROJE+'/t.md']['ozet'];self.assertEqual(len(t),120);self.assertTrue(t.endswith('…'))
        self.assertEqual(o[PROJE+'/k.md']['ozet'],'k'*119+'…')
    def test_eleme_ve_fihrist_arsivde(self):
        self.claude_not('-p','g.md','---\nvisibility: private\n---\nx\n')
        self.claude_not('-p','e.md','---\nstatus: superseded\n---\nx\n')
        self.claude_not('-p','t.md','temiz\n')
        self.claude_not('-p','MEMORY.md','- [T](t.md)\n')
        self.kuru()
        o=self.plan()['ogeler']
        self.assertEqual(o['-p/g.md']['karar'],'arsiv');self.assertEqual(o['-p/e.md']['karar'],'arsiv')
        self.assertEqual(o['-p/MEMORY.md']['karar'],'arsiv');self.assertEqual(o['-p/t.md']['karar'],'ekle')
        b=self.bolum(self.rapor/'aktarim-raporu-t1.md','Motor eleme')
        self.assertIn('- -p/g.md · gizli',b);self.assertIn('- -p/e.md · emekli-status',b)
        self.assertFalse(any('t.md' in x for x in b))
    def test_hassas_klasorlu_claude_notu_yalniz_arsiv(self):
        (self.root/'fs/home/u/password-vault').mkdir(parents=True)
        self.claude_not('-home-u-password-vault','a.md','x\n')
        self.kuru()
        self.assertEqual(self.plan()['ogeler']['-home-u-password-vault/a.md']['karar'],'arsiv')

class Rapor(Taban):
    def test_bolumler_ve_sayilar(self):
        self.klasorler()
        self.yaz(self.kasa/'wiki/emekli.md','---\nstatus: superseded\n---\neski\n')
        self.yaz(self.kasa/'wiki/gizli.md','---\nvisibility: private\n---\ngizli\n')
        self.yaz(self.kasa/'wiki/password-vault/x.md','---\ntitle: X\n---\ngovde\n')
        self.yaz(self.kasa/'.raw/x.pdf','')
        (self.kasa/'.raw/x.pdf').write_bytes(bytes([0xff,0xfe,0x00,0x80,0xc3,0x28])*50)
        rapor=self.kuru()
        b=self.bolumler(rapor)
        self.assertEqual(list(b),['Sayılar','Emekli/gizli işaretli kasa sayfaları','Motor eleme koşuluna takılanlar',
            'Oturum başında yüklenecek Claude notları (klasör bazında sayı)','Klasörü bulunamayan Claude notları (aranınca bulunur)',
            'İkili ham dosyalar (süzülmedi)','Arşiv (klasör bazında sayı)','İçinde sır benzeri ifade geçen dosyalar (maskelenmeden aktarılır)'])
        proje=str(self.root/'fs/home/u/proj')
        self.assertIn('- %s · 6'%proje,b['Oturum başında yüklenecek Claude notları (klasör bazında sayı)'])
        self.assertIn('- %s/y.md'%YOK,b['Klasörü bulunamayan Claude notları (aranınca bulunur)'])
        em=[x for x in b['Emekli/gizli işaretli kasa sayfaları'] if x.startswith('- [ ]')]
        self.assertEqual(sorted(em),['- [ ] wiki/emekli.md · superseded · etkin yap','- [ ] wiki/gizli.md · gizli · etkin yap'])
        self.assertIn('- wiki/password-vault/x.md · hassas-klasor',b['Motor eleme koşuluna takılanlar'])
        self.assertIn('- .raw/x.pdf',b['İkili ham dosyalar (süzülmedi)'])
        self.assertEqual(sorted(x for x in b['Arşiv (klasör bazında sayı)'] if x.startswith('- ')),['- %s · 1'%PROJE,'- %s · 1'%YOK])
        sayilar='\n'.join(b['Sayılar'])
        for s in ('Claude notu: 7','Her-zaman (oturum başında yüklenecek): 6','Arandiginda (aranınca bulunur): 1','Kasa wiki sayfası: 3','Ham dosya: 1 (ikili: 1)','Süre:'):
            self.assertIn(s,sayilar)
        self.assertNotIn('Model',sayilar);self.assertNotIn('en_yakin',sayilar)
    def test_eski_onay_bolumleri_yok(self):
        self.klasorler()
        m=self.kuru().read_text(encoding='utf-8')
        for s in ('Her zaman adayları','Aday ama sığmadı','Sır nedeniyle maskelenenler','[ ] %s/a.md'%PROJE):self.assertNotIn(s,m)
        p=self.plan()
        for a in ('her_zaman_onay','her_zaman_sigmadi'):self.assertNotIn(a,p)
    def test_sir_bilgi_listesi_onaysiz_ve_degersiz(self):
        self.klasorler()
        self.yaz(self.kasa/'.raw/sources/s.txt','anahtar '+SAHTE_ANAHTAR+'\n')
        rapor=self.kuru()
        b=self.bolum(rapor,'İçinde sır')
        self.assertTrue(any(re.fullmatch(r'- %s/s\.md · [1-9]\d* işaret'%PROJE,x) for x in b))
        self.assertTrue(any(re.fullmatch(r'- \.raw/sources/s\.txt · [1-9]\d* işaret',x) for x in b))
        self.assertFalse(any(x.startswith('- [') for x in b))
        self.assertNotIn(SAHTE_ANAHTAR,rapor.read_text(encoding='utf-8'))
    def test_dosya_izinleri_ve_sha(self):
        self.claude_not('-p','a.md','x')
        rapor=self.kuru()
        self.assertEqual(rapor.stat().st_mode&0o777,0o600)
        plan=self.hedef/'state/aktarim-t1-plan.json'
        self.assertEqual(plan.stat().st_mode&0o777,0o600)
        self.assertEqual(self.rapor.stat().st_mode&0o777,0o700)
        self.assertEqual(self.plan()['sha_envanteri']['-p/a.md'],__import__('hashlib').sha256(b'x').hexdigest())

if __name__=='__main__':unittest.main()
