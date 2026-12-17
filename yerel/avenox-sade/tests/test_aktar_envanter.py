import sys, os, shutil, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import istemci, aktar_envanter as ae

SAHTE_ANAHTAR='sk-'+'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8'

class Taban(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.root,True)
        self.claude=self.root/'claude';self.kasa=self.root/'kasa';self.durum=self.root/'durum'
        self.claude.mkdir();self.kasa.mkdir();self.durum.mkdir()
        self.k=ae.Kaynaklar(self.claude,self.kasa)
    def yaz(self,yol,metin):
        yol=Path(yol);yol.parent.mkdir(parents=True,exist_ok=True)
        yol.write_text(metin,encoding='utf-8');return yol
    def claude_not(self,klasor,ad,metin):
        return self.yaz(self.claude/klasor/'memory'/ad,metin)
    def env(self):
        return ae.envanter(self.k,self.durum,kok=self.root/'fs')
    def bul(self,goreli):
        return next(n for n in self.env()[0] if n.goreli==goreli)

class Envanter(Taban):
    def test_klasor_yolu_tire_belirsizligi(self):
        (self.root/'t/a/b-c').mkdir(parents=True)
        self.assertEqual(ae.klasor_yolu('-a-b-c',self.root/'t'),self.root/'t/a/b-c')
        (self.root/'t/a/b/c').mkdir(parents=True)
        self.assertIsNone(ae.klasor_yolu('-a-b-c',self.root/'t'))
        self.assertIsNone(ae.klasor_yolu('-yok',self.root/'t'))
    def test_sir_sayilir(self):
        self.claude_not('-p','a.md','---\nname: a\n---\nanahtar '+SAHTE_ANAHTAR+'\n')
        self.assertGreater(self.bul('-p/a.md').sir,0)
        self.claude_not('-p','b.md','temiz not\n')
        self.assertEqual(self.bul('-p/b.md').sir,0)
    def test_eleme(self):
        self.claude_not('-p','a.md','---\nstatus: superseded\n---\nx\n')
        self.claude_not('-p','b.md','---\nvisibility: private\n---\nx\n')
        self.claude_not('-p','c.md','---\nname: c\n---\nx\n')
        self.claude_not('-home-u-kasa-x','d.md','x\n')
        self.assertEqual(self.bul('-p/a.md').eleme,['emekli-status'])
        self.assertEqual(self.bul('-p/b.md').eleme,['gizli'])
        self.assertEqual(self.bul('-p/c.md').eleme,[])
        self.assertEqual(self.bul('-home-u-kasa-x/d.md').eleme,['hassas-klasor'])
    def test_eleme_durum_alani_motor_kuraliyla(self):
        self.claude_not('-p','a.md','---\ndurum: eski\n---\nx\n')
        self.claude_not('-p','b.md','---\nstatus: active\ndurum: eski\n---\nx\n')
        self.claude_not('-p','c.md','---\ndurum: etkin\n---\nx\n')
        self.assertEqual(self.bul('-p/a.md').eleme,['emekli-status'])
        self.assertEqual(self.bul('-p/b.md').eleme,[])
        self.assertEqual(self.bul('-p/c.md').eleme,[])
    def test_memory_md_ad_haritasinda_yok(self):
        self.claude_not('-p','MEMORY.md','x');self.claude_not('-p','a.md','x')
        self.assertEqual(ae._ad_haritasi(self.claude),{'a.md':'-p/a.md'})
    def test_kovalar(self):
        esik=datetime(2026,12,12,12,tzinfo=timezone.utc).astimezone()
        yeni=self.claude_not('-p','yeni.md','x');os.utime(yeni,(esik.timestamp()+100,esik.timestamp()+100))
        for ad in ('atifsiz.md','atifli.md','MEMORY.md'):
            f=self.claude_not('-p',ad,'x');os.utime(f,(esik.timestamp()-100,)*2)
        kaynaklar,_=self.env()
        self.assertEqual(next(n for n in kaynaklar if n.goreli=='-p/MEMORY.md').tur,'memory-fihrist')
        kv=ae.kovalar(kaynaklar,esik,{'-p/atifli.md':{'wiki/x.md'}})
        ad=lambda l:[n.goreli for n in l]
        self.assertEqual((ad(kv['a']),ad(kv['b']),ad(kv['c'])),(['-p/yeni.md'],['-p/atifsiz.md'],['-p/atifli.md']))
    def test_fihristte(self):
        self.claude_not('-p','var.md','x');self.claude_not('-p','yok.md','x')
        self.claude_not('-p','MEMORY.md','- [Var](var.md) - kanca\n')
        self.assertTrue(self.bul('-p/var.md').fihristte)
        self.assertFalse(self.bul('-p/yok.md').fihristte)
    def test_symlink_atlanir(self):
        h=self.claude_not('-p','hedef.md','x')
        (self.claude/'-p/memory/baglanti.md').symlink_to(h)
        kaynaklar,atlanan=self.env()
        self.assertNotIn('-p/baglanti.md',[n.goreli for n in kaynaklar])
        self.assertEqual(atlanan,[self.claude/'-p/memory/baglanti.md'])
    def test_kirik_memory_symlink_atlanir(self):
        (self.claude/'-p').mkdir()
        (self.claude/'-p/memory').symlink_to(self.root/'yok')
        kaynaklar,atlanan=self.env()
        self.assertEqual((kaynaklar,atlanan),([],[self.claude/'-p/memory']))
    def test_proje_yolu_hassas(self):
        (self.root/'fs/kasa/x').mkdir(parents=True)
        self.claude_not('-kasa-x','n.md','x')
        self.assertEqual(self.bul('-kasa-x/n.md').eleme,['hassas-klasor'])
        k=ae.Kaynak('claude',self.root/'n.md','-p/n.md','',0.0,False,proje='/home/u/Kasa/x')
        self.assertEqual(ae.eleme_kosullari(k),['hassas-klasor'])
    def test_ikili_raw(self):
        p=self.kasa/'.raw/x.pdf';p.parent.mkdir(parents=True)
        p.write_bytes(bytes([0xff,0xfe,0x00,0x80,0xc3,0x28])*50)
        n=self.bul('.raw/x.pdf')
        self.assertEqual((n.tur,n.ikili,n.sir,n.govde),('raw',True,0,''))
    def test_wiki_ve_sha(self):
        self.yaz(self.kasa/'wiki/concepts/a.md','---\ntitle: A\n---\ngovde\n')
        kaynaklar,_=self.env()
        n=kaynaklar[0]
        self.assertEqual((n.tur,n.goreli,n.govde,n.on_bilgi['title']),('wiki','wiki/concepts/a.md','govde\n','A'))
        self.assertEqual(list(ae.sha_envanteri(kaynaklar)),['wiki/concepts/a.md'])
    def test_proje_cozumu(self):
        (self.root/'fs/a/b-c').mkdir(parents=True)
        self.claude_not('-a-b-c','n.md','x')
        n=self.bul('-a-b-c/n.md')
        self.assertEqual((n.klasor,n.proje),('-a-b-c',str(self.root/'fs/a/b-c')))

class Kapsam(Taban):
    def sayfa(self,goreli):
        return ae.Kaynak('wiki',self.kasa/goreli,goreli,'',0.0,False)
    def test_kasa_kapsami(self):
        (self.root/'fs/a/b').mkdir(parents=True);(self.root/'fs/a/c').mkdir(parents=True)
        self.yaz(self.kasa/'wiki/entities/x.md','bkz `~/.claude/projects/-a-b/memory/n1.md`\n')
        self.yaz(self.kasa/'wiki/entities/y.md','~/.claude/projects/-a-b/memory/n1.md ve ~/.claude/projects/-a-c/memory/n2.md\n')
        self.yaz(self.kasa/'wiki/concepts/z.md','~/.claude/projects/-a-b/memory/n1.md\n')
        self.yaz(self.kasa/'.raw/sources/s.md','/home/u/.claude/projects/-a-b/memory/n3.md\n')
        at=ae.kasa_atiflari(self.kasa)
        self.assertEqual(at['-a-b/n1.md'],{'wiki/entities/x.md','wiki/entities/y.md','wiki/concepts/z.md'})
        self.assertNotIn('x.md',at)
        self.assertEqual(at['-a-b/n3.md'],{'.raw/sources/s.md'})
        kok=self.root/'fs'
        self.assertEqual(ae.kasa_kapsami(self.sayfa('wiki/entities/x.md'),at,kok),('proje',str(kok/'a/b')))
        self.assertEqual(ae.kasa_kapsami(self.sayfa('wiki/entities/y.md'),at,kok),('genel',None))
        self.assertEqual(ae.kasa_kapsami(self.sayfa('wiki/concepts/z.md'),at,kok),('genel',None))

class Atif(Taban):
    def test_bos_ad_tekil_baglanir_cift_baglanmaz(self):
        self.claude_not('-p','tekil-not.md','x');self.claude_not('-p','ortak.md','x');self.claude_not('-q','ortak.md','x')
        self.claude_not('-p','MEMORY.md','x');self.claude_not('-q','MEMORY.md','x')
        self.yaz(self.kasa/'.raw/sources/s.md','bkz `tekil-not.md`, `ortak.md`, `MEMORY.md`, `yok.md`.\n')
        self.yaz(self.kasa/'wiki/entities/e.md','Ayrıntı `tekil-not.md` içinde.\n')
        at=ae.kasa_atiflari(self.kasa,self.claude)
        self.assertEqual(at,{'-p/tekil-not.md':{'.raw/sources/s.md','wiki/entities/e.md'}})
    def test_bos_ad_claude_kok_olmadan_yok_sayilir(self):
        self.claude_not('-p','tekil-not.md','x')
        self.yaz(self.kasa/'wiki/a.md','`tekil-not.md`\n')
        self.assertEqual(ae.kasa_atiflari(self.kasa),{})
    def test_url_kodlu_tam_yol(self):
        self.yaz(self.kasa/'wiki/a.md','[x](/home/u/.claude/projects/-p/memory/bir%20not.md)\n')
        self.assertEqual(ae.kasa_atiflari(self.kasa),{'-p/bir not.md':{'wiki/a.md'}})

class Yakin(Taban):
    def test_en_yakin(self):
        dk=self.root/'dizinli'
        for ad,baslik,metin in (('a','Arı yetiştirme','kovan bal arısı oğul ana arı'),('b','Domates bahçesi','sulama fide toprak gübre'),('c','Gitar akordu','telli çalgı perde akort')):
            self.yaz(dk/'vault/wiki/concepts'/(ad+'.md'),'---\ntitle: %s\n---\n%s\n'%(baslik,metin))
        n=ae.Kaynak('claude',self.root/'n.md','-p/n.md','',0.0,False,on_bilgi=dict(name='kovan notu',description='bal arısı kovanı ve oğul'))
        r=ae.en_yakin(dk,n)
        self.assertIn('wiki/concepts/a.md',r[:3])
        self.assertLessEqual(len(r),3)

class Zaman(Taban):
    def test_engine_timeout(self):
        sahte=mock.Mock(returncode=0,stdout='{}')
        with mock.patch.object(istemci.subprocess,'run',return_value=sahte) as run:
            istemci.engine(self.root,['sync']);istemci.engine(self.root,['sync'],timeout=600)
        self.assertEqual([c.kwargs['timeout'] for c in run.call_args_list],[25,600])

if __name__=='__main__':unittest.main()
