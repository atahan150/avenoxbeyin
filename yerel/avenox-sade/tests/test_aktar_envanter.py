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
    def test_klasor_yolu_birebir_aday_kazanir(self):
        (self.root/'t/ghost-order').mkdir(parents=True)
        (self.root/'t/ghost_order').mkdir(parents=True)
        self.assertEqual(ae.klasor_yolu('-ghost-order',self.root/'t'),self.root/'t/ghost-order')
    def test_klasor_yolu_birebir_aday_yoksa_belirsiz(self):
        (self.root/'t/a_b').mkdir(parents=True)
        (self.root/'t/a.b').mkdir(parents=True)
        self.assertIsNone(ae.klasor_yolu('-a-b',self.root/'t'))
    def test_klasor_yolu_kesilirse_kapali_basarisiz(self):
        (self.root/'t/a-b').mkdir(parents=True)
        for c in '_.@ !#$%&+,;=~^`{}()[]'[:20]:(self.root/'t'/('a'+c+'b')).mkdir()
        self.assertIsNone(ae.klasor_yolu('-a-b',self.root/'t'))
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
    def test_fihrist_bilgisi(self):
        self.claude_not('-p','var.md','x');self.claude_not('-p','yok.md','x');self.claude_not('-p','iki.md','x');self.claude_not('-p','url.md','x')
        self.claude_not('-p','MEMORY.md','- [Var Başlık](var.md) — açıklama  bir\n- [İki](./iki.md) - ikinci: \n- [Url](url%2Emd#bolum) :  üçüncü\n- [Yinelenen](var.md) — ikinci satır yok sayılır\n')
        self.assertEqual(self.bul('-p/var.md').fihrist,('Var Başlık','açıklama bir'))
        self.assertEqual(self.bul('-p/iki.md').fihrist,('İki','ikinci:'))
        self.assertEqual(self.bul('-p/url.md').fihrist,('Url','üçüncü'))
        self.assertIsNone(self.bul('-p/yok.md').fihrist)
    def test_fihrist_satirlari(self):
        self.assertEqual(ae.fihrist_satirlari('metin\n- [A](a.md)\n- [B](b.md) — c\n'),{'a.md':('A',''),'b.md':('B','c')})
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

class Zaman(Taban):
    def test_engine_timeout(self):
        sahte=mock.Mock(returncode=0,stdout='{}')
        with mock.patch.object(istemci.subprocess,'run',return_value=sahte) as run:
            istemci.engine(self.root,['sync']);istemci.engine(self.root,['sync'],timeout=600)
        self.assertEqual([c.kwargs['timeout'] for c in run.call_args_list],[25,600])

if __name__=='__main__':unittest.main()
