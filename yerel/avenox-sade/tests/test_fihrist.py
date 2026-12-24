import os, sys, io, json, shutil, tempfile, unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import fihrist

SON='Diğer konular için `hafiza ara <konu>`; {} not arşivde.'

def ob(**k):
    return '---\n'+'\n'.join(f'{a}: {json.dumps(b,ensure_ascii=False)}' for a,b in k.items())+'\n---\n'

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.v=self.root/'vault'
        (self.v/'notes').mkdir(parents=True)
        self.home=self.tmp/'home'
        self.cwd=self.home/'x'/'y'
        self.cwd.mkdir(parents=True)
        p=mock.patch.object(Path,'home',return_value=self.home)
        p.start();self.addCleanup(p.stop)
    def yaz(self,ad,metin,ust='notes'):
        p=self.v/ust/ad
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(metin,encoding='utf-8')
    def indeks(self,**k):
        return fihrist.index(self.cwd,self.root,**k)

class Fihrist(Taban):
    def test_depo_tek_gecista_okunur(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='bir')+'g')
        self.yaz('b.md',ob(yukle='her-zaman',durum='arsiv',ozet='iki')+'g')
        self.yaz('c.md',ob(yukle='arandiginda')+'g')
        with mock.patch.object(fihrist.notlar,'oku',wraps=fihrist.notlar.oku) as o:
            t=self.indeks()
        self.assertEqual(o.call_count,3)
        self.assertIn('1 not arşivde',t)
    def test_yalniz_her_zaman_girer(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='genel ozet bir')+'govde')
        self.yaz('b.md',ob(kapsam='proje',proje=str(self.cwd),yukle='arandiginda',ozet='aranan ozet')+'g')
        self.yaz('c.md',ob(yukle='her-zaman',durum='arsiv',ozet='arsiv ozet')+'g')
        t=self.indeks()
        self.assertIn('genel ozet bir',t)
        self.assertNotIn('aranan ozet',t)
        self.assertNotIn('arsiv ozet',t)
    def test_proje_seviye_sirasi(self):
        self.yaz('a.md',ob(kapsam='proje',proje=str(self.cwd.parent),yukle='her-zaman',ozet='ust ozet')+'g')
        self.yaz('b.md',ob(kapsam='proje',proje=str(self.cwd),yukle='her-zaman',ozet='alt ozet')+'g')
        self.yaz('c.md',ob(kapsam='proje',proje=str(self.tmp/'baska'),yukle='her-zaman',ozet='yabanci ozet')+'g')
        t=self.indeks()
        self.assertLess(t.index(f'## {self.cwd}\n'),t.index(f'## {self.cwd.parent}\n'))
        self.assertLess(t.index('alt ozet'),t.index('ust ozet'))
        self.assertNotIn('yabanci ozet',t)
    def test_ozet_yoksa_govde(self):
        self.yaz('a.md',ob(yukle='her-zaman')+'k'*150)
        self.assertIn('- a — '+'k'*100+'\n',self.indeks())
        self.assertNotIn('k'*101,self.indeks())
    def test_ozet_120_tam(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='z'*120)+'g')
        self.assertIn('- a — '+'z'*120+'\n',self.indeks())
    def test_bos_ozet_govde_baslik(self):
        self.yaz('a.md',ob(yukle='her-zaman',title='Yalniz Baslik')+'')
        t=self.indeks()
        self.assertIn('- Yalniz Baslik\n',t)
        self.assertNotIn('- \n',t)
    def test_satir_baslik_ve_ozet(self):
        self.yaz('a.md',ob(yukle='her-zaman',title='Başlık Bir',ozet='özet bir')+'g')
        self.yaz('b.md',ob(yukle='her-zaman',title='Aynı Metin',ozet='Aynı Metin')+'g')
        self.yaz('c.md',ob(yukle='her-zaman',title='Özetsiz')+'ilk paragraf\n\nikinci')
        t=self.indeks()
        self.assertIn('\n- Başlık Bir — özet bir\n',t)
        self.assertIn('\n- Aynı Metin\n',t)
        self.assertIn('\n- Özetsiz — ilk paragraf\n',t)
    def test_grup_yok_not_var(self):
        self.yaz('a.md',ob(ozet='aranan')+'g')
        self.yaz('r.md',ob(durum='arsiv')+'g')
        for part in ('all','near'):
            t=self.indeks(part=part)
            self.assertTrue(t.startswith(('# Hafıza','En yakın')))
            self.assertTrue(t.endswith(SON.format(1)))
            self.assertNotIn('## ',t)
        self.assertEqual(self.indeks(part='above'),'')
    def test_yalniz_arsiv_notu(self):
        self.yaz('r.md',ob(durum='arsiv')+'g')
        self.assertTrue(self.indeks().endswith(SON.format(1)))
    def test_gun_notu_bugun(self):
        simdi=datetime.now(timezone.utc)
        yarin=(simdi+timedelta(days=1)).isoformat();dun=(simdi-timedelta(days=1)).isoformat()
        self.yaz('g1.md',ob(kapsam='gun',proje=str(self.cwd),preference_until=yarin,title='Acik')+'bugun icerik')
        self.yaz('g2.md',ob(kapsam='gun',proje=str(self.cwd),preference_until=dun,title='Kapali')+'eski icerik')
        self.yaz('h.md',ob(kapsam='proje',proje=str(self.cwd),yukle='her-zaman',ozet='sabit')+'g')
        t=self.indeks(simdi=simdi)
        self.assertIn('- Bugün · Acik: bugun icerik',t)
        self.assertNotIn('Kapali',t)
        self.assertLess(t.index('Bugün ·'),t.index('- h — sabit'))
    def test_son_satir(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='bir')+'g')
        for i in range(3):self.yaz(f'r{i}.md',ob(durum='arsiv')+'g')
        t=self.indeks()
        self.assertTrue(t.endswith(SON.format(3)))
        self.assertEqual(t.count('Diğer konular için'),1)
    def test_tek_grup_near_above(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='bir')+'g')
        self.assertEqual(self.indeks(part='above',limit=9000),'')
        n=self.indeks(part='near',limit=9000)
        self.assertTrue(n.endswith(SON.format(0)))
        self.assertEqual((n+self.indeks(part='above')).count('Diğer konular için'),1)
    def test_cok_grup_son_satir_bir_kez(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='genel')+'g')
        self.yaz('b.md',ob(kapsam='proje',proje=str(self.cwd),yukle='her-zaman',ozet='proje')+'g')
        n=self.indeks(part='near');a=self.indeks(part='above')
        self.assertNotIn('Diğer konular için',n)
        self.assertTrue(a.endswith(SON.format(0)))
        self.assertIn('proje',n);self.assertIn('## Genel',a)
        self.assertEqual(self.indeks().count('Diğer konular için'),1)
    def test_emekli_status_girmez(self):
        self.yaz('a.md',ob(yukle='her-zaman',status='deprecated',ozet='emekli ozet')+'g')
        self.yaz('b.md',ob(yukle='her-zaman',ozet='canli')+'g')
        t=self.indeks()
        self.assertNotIn('emekli ozet',t)
        self.assertTrue(t.endswith(SON.format(1)))
    def test_30_not_butce(self):
        for i in range(30):self.yaz(f'n{i}.md',ob(yukle='her-zaman',ozet=f'{i:02d}'+'o'*118)+'g')
        self.assertLessEqual(fihrist.units(self.indeks()),6000)
        for p in ('near','above'):
            self.assertLessEqual(fihrist.units(self.indeks(part=p,limit=9000)),9000)
    def test_legacy_yok(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='canli')+'g')
        m=self.home/'.claude/projects'/fihrist.re.sub(r'[^A-Za-z0-9-]','-',str(self.cwd))/'memory/MEMORY.md'
        m.parent.mkdir(parents=True);m.write_text('ESKI HAFIZA')
        self.assertNotIn('ESKI HAFIZA',self.indeks())
    def test_kisaltma_uyarisi(self):
        for i in range(10):self.yaz(f'n{i}.md',ob(yukle='her-zaman',ozet='o'*100)+'g')
        t=self.indeks(limit=400)
        self.assertTrue(t.endswith('… Fihrist kısaltıldı. Eksik konu için `hafiza ara <konu>`.'))
        self.assertNotIn('MEMORY.md',t)
    def zaman(self,ad,t):
        os.utime(self.v/'notes'/ad,(t,t))
    def test_her_zaman_yeniden_eskiye(self):
        for ad,t in (('a.md',1000),('b.md',3000),('c.md',2000)):
            self.yaz(ad,ob(yukle='her-zaman',title=ad,ozet='o '+ad)+'g');self.zaman(ad,t)
        t=self.indeks()
        self.assertLess(t.index('o b.md'),t.index('o c.md'))
        self.assertLess(t.index('o c.md'),t.index('o a.md'))
    def test_ozetler_kisalir_basliklar_kalir(self):
        for i in range(40):
            self.yaz(f'n{i:02d}.md',ob(yukle='her-zaman',title=f'Baslik{i:02d}',ozet=' '.join(['kelime']*17))+'g')
        tam=self.indeks(limit=10**6)
        self.assertGreater(fihrist.units(tam),5000)
        t=self.indeks(limit=5000)
        self.assertLessEqual(fihrist.units(t),5000)
        self.assertNotIn('Fihrist kısaltıldı',t)
        self.assertIn('…',t)
        for i in range(40):self.assertIn(f'Baslik{i:02d}',t)
    def test_cok_notta_en_eski_duser(self):
        for i in range(60):
            ad=f'n{i:02d}.md'
            self.yaz(ad,ob(yukle='her-zaman',title=f'Baslik{i:02d}',ozet=' '.join(['kelime']*17))+'g');self.zaman(ad,1000+i)
        t=self.indeks(limit=2500)
        self.assertLessEqual(fihrist.units(t),2500)
        self.assertTrue(t.endswith('… Fihrist kısaltıldı. Eksik konu için `hafiza ara <konu>`.'))
        self.assertIn('Baslik59',t)
        self.assertNotIn('Baslik00',t)
    def test_kisalt_kelime_siniri(self):
        self.assertEqual(fihrist._kisalt('aaa bbb ccc ddd',9),'aaa bbb…')
        self.assertEqual(fihrist._kisalt('kisa',9),'kisa')
    def test_bos_kasa(self):
        self.assertEqual(self.indeks(),'')

class Ana(Taban):
    def calis(self,girdi,argv):
        out=io.StringIO()
        with mock.patch.object(sys,'stdin',io.StringIO(json.dumps(girdi))),mock.patch.object(sys,'argv',['f']+argv),redirect_stdout(out):
            fihrist.main()
        return out.getvalue()
    def test_main_codex_tek_parca(self):
        self.yaz('a.md',ob(yukle='her-zaman',ozet='genel')+'g')
        self.yaz('b.md',ob(kapsam='proje',proje=str(self.cwd),yukle='her-zaman',ozet='proje')+'g')
        bekci=self.home/'Genel/ikinci-beyin/bekci'
        bekci.parent.mkdir(parents=True);shutil.copytree(self.root,bekci)
        o=json.loads(self.calis({'cwd':str(self.cwd)},[]))
        m=o['hookSpecificOutput']['additionalContext']
        self.assertIn('## Genel',m);self.assertIn(f'## {self.cwd}',m)
        self.assertEqual(m.count('Diğer konular için'),1)

if __name__=='__main__':unittest.main()
