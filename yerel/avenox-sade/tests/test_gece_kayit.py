import sys, os, json, hashlib, unittest
from datetime import datetime, timedelta
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
from tests.test_yonet import Taban, ob
import notlar, gece_kayit

GUN=86400

class Kayit(Taban):
    def setUp(self):
        super().setUp()
        self.simdi=datetime.now().astimezone()
    def not_(self,ad,yukle='arandiginda',govde=None,mtime=None,**o):
        meta=dict(title=ad,kapsam='proje',proje=str(self.cwd),yukle=yukle,durum='etkin')
        if yukle=='her-zaman':meta['ozet']='Özet'
        meta.update(o)
        meta={k:v for k,v in meta.items() if v is not None}
        self.yaz(f'notes/{ad}.md',ob(**meta)+(govde or f'# {ad}\n\ngövde\n'))
        if mtime is not None:os.utime(self.v/f'notes/{ad}.md',(mtime,mtime))
        return notlar.oku(self.v,f'notes/{ad}.md')
    def sha(self,n):
        return hashlib.sha256(n.yol.read_bytes()).hexdigest()
    def satir(self,n,durum,gun,sha=None,karar='kisalt'):
        gece_kayit.ekle(self.root,dict(kimlik=n.kimlik,karar=karar,durum=durum,gerekce='g',kosu='k',
            eski_sha='e',sonuc_sha=sha or self.sha(n),eski_dosya=None,zaman=int(self.simdi.timestamp()-gun*GUN)))
    def adlar(self,**k):
        return [n.baslik for n in gece_kayit.adaylar(self.root,self.simdi,**k)]

    def test_ekle_ve_oku(self):
        r=gece_kayit.ekle(self.root,dict(kimlik='x',durum='atlandi'))
        self.assertEqual(len(r['id']),8);self.assertIsInstance(r['zaman'],int)
        self.assertEqual(gece_kayit.satirlar(self.root),[r])
        gece_kayit.ekle(self.root,dict(id='abc',zaman=5,kimlik='y'))
        self.assertEqual(gece_kayit.satirlar(self.root)[1]['id'],'abc')
        p=self.root/'state/gece/kararlar.jsonl'
        self.assertEqual(p.stat().st_mode&0o777,0o600)
        self.assertEqual(p.parent.stat().st_mode&0o777,0o700)
    def test_eski_sakla_kip_ve_ad(self):
        raw='gizli not metni\n'.encode()
        yol=gece_kayit.eski_sakla(self.root,raw,self.simdi)
        self.assertTrue(yol.startswith('state/gece/eski/'))
        self.assertTrue(yol.endswith('-'+hashlib.sha256(raw).hexdigest()[:12]+'.md'))
        self.assertNotIn('gizli',yol)
        p=self.root/yol
        self.assertEqual((p.read_bytes(),p.stat().st_mode&0o777),(raw,0o600))
    def test_eski_sakla_ayni_bayt_iki_kez(self):
        raw=b'ayni\n'
        a=gece_kayit.eski_sakla(self.root,raw,self.simdi)
        b=gece_kayit.eski_sakla(self.root,raw,self.simdi)
        self.assertEqual(a,b)
        c=gece_kayit.eski_sakla(self.root,b'baska\n',self.simdi)
        self.assertEqual((self.root/c).read_bytes(),b'baska\n')
    def test_atlama_bes_gun(self):
        a=self.not_('a');self.satir(a,'uygulandi',4)
        self.assertEqual(self.adlar(),[])
        os.remove(self.root/'state/gece/kararlar.jsonl')
        self.satir(a,'uygulandi',6)
        self.assertEqual(self.adlar(),['a'])
    def test_geri_alinan_suresiz_atlanir(self):
        a=self.not_('a');self.satir(a,'geri_alindi',30)
        self.assertEqual(self.adlar(),[])
        with a.yol.open('a') as f:f.write('ek\n')
        self.assertEqual(self.adlar(),['a'])
    def test_private_suresiz_atlanir(self):
        a=self.not_('a');self.satir(a,'private',30,karar=None)
        self.assertEqual(self.adlar(),[])
        with a.yol.open('a') as f:f.write('ek\n')
        self.assertEqual(self.adlar(),['a'])
    def test_sira_dort_grup(self):
        simdi=self.simdi.timestamp()
        g3=self.not_('g3','her-zaman',mtime=simdi-50*GUN);self.satir(g3,'uygulandi',9)
        g4=self.not_('g4','arandiginda',mtime=simdi-50*GUN);self.satir(g4,'uygulandi',8)
        g1=self.not_('g1','arandiginda',mtime=simdi-60*GUN);self.satir(g1,'uygulandi',20)
        with g1.yol.open('a') as f:f.write('ek\n')
        g2b=self.not_('g2b','arandiginda',mtime=simdi-70*GUN)
        g2a=self.not_('g2a','her-zaman',mtime=simdi-10*GUN)
        self.assertEqual(self.adlar(),['g1','g2a','g2b','g3','g4'])
    def test_grup_ici_siralar(self):
        simdi=self.simdi.timestamp()
        self.not_('y1',mtime=simdi-30*GUN);self.not_('y2',mtime=simdi-40*GUN)
        self.assertEqual(self.adlar(),['y2','y1'])
    def test_sinir_80(self):
        for i in range(3):self.not_(f'n{i}')
        self.assertEqual(len(self.adlar(sinir=2)),2)
        self.assertEqual(gece_kayit.GECE_SINIR,80)
    def test_gun_ve_klasorsuz_haric(self):
        self.not_('gun',kapsam='gun')
        self.not_('yok',proje=str(self.home/'olmayan'))
        self.not_('genel',kapsam='genel',proje=None)
        self.not_('var')
        self.assertEqual(sorted(self.adlar()),['genel','var'])
    def test_gecmis_geri_alinan_eski_de_gelir(self):
        a=self.not_('a')
        self.satir(a,'uygulandi',20);self.satir(a,'geri_alindi',15);self.satir(a,'uygulandi',2)
        h=gece_kayit.gecmis(self.root,a.kimlik,self.simdi)
        self.assertEqual([x['durum'] for x in h],['geri_alindi','uygulandi'])
        self.assertEqual(h[0]['gerekce'],'sahip geri aldı');self.assertEqual(h[1]['gerekce'],'g')
        self.assertEqual(set(h[0]),{'zaman','karar','durum','gerekce'})
        self.assertEqual(len(h[0]['zaman']),len('2026-01-01T10:00+03:00'))
        self.assertEqual(gece_kayit.gecmis(self.root,'baska',self.simdi),[])

if __name__=='__main__':unittest.main()
