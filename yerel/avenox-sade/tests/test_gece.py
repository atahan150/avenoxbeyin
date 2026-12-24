import sys, json, unittest
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
from tests.test_yonet import Taban, ob
import notlar, yonet, gece

class Gece(Taban):
    def gece_notu(self,yol,yukle,govde,**o):
        meta=dict(title='Eski başlık',kapsam='proje',proje=str(self.cwd),yukle=yukle,durum='etkin')
        if yukle=='her-zaman':meta['ozet']='Eski özet'
        meta.update(o)
        meta={k:v for k,v in meta.items() if v is not None}
        self.yaz(yol,ob(**meta)+govde)
        return notlar.oku(self.v,yol)
    def kur(self,yukle='arandiginda',govde='# Eski başlık\n\nBirinci paragraf.\n\nİkinci paragraf.\n',**o):
        n=self.gece_notu('notes/a.md',yukle,govde,**o)
        return gece.GeceReview(self.root,n),n
    def oku(self,r):
        self.oku_hepsi(r,r.hedef_ref)
    def edit(self,**k):
        a=dict(title='-',ozet='-',old='-',new='-',reason='kısalt')
        a.update(k);return a
    def hazir(self,**kw):
        r,n=self.kur(**kw);self.oku(r);return r,n
    def metin(self,n):
        return n.yol.read_bytes().decode()

    def test_arac_yonet_ile_kabul(self):
        self.assertEqual(gece.arac({'name':'keep','arguments':{'reason':'x'}}),('keep',{'reason':'x'}))
        self.assertEqual(gece.arac({'name':'search','arguments':{'query':'','page':'1'}})[0],'search')
        with self.assertRaises(ValueError):
            gece.arac({'name':'create','arguments':{'reason':'x'}})
        self.assertIn('create',[t['name'] for t in portal_tools()])
    def test_arac_bilinmeyen_alan_reddedilir(self):
        with self.assertRaises(ValueError):
            gece.arac({'name':'edit','arguments':dict(title='-',ozet='-',old='-',new='-')})
        with self.assertRaises(ValueError):
            gece.arac({'name':'keep','arguments':{'reason':''}})
        with self.assertRaises(ValueError):
            gece.arac({'name':'keep','arguments':{'reason':'x'*8193}})
        with self.assertRaises(ValueError):
            gece.arac({'name':'keep','arguments':{'reason':1}})
    def test_okumadan_karar_verilemez(self):
        r,_=self.kur()
        with self.assertRaises(ValueError):r.call('keep',dict(reason='gerek yok'))
    def test_keep_staged(self):
        r,_=self.hazir()
        self.assertEqual(r.call('keep',dict(reason='gerek yok')),dict(status='staged'))
        self.assertEqual(r.karar_metni,'dokunma')
        with self.assertRaises(ValueError):r.call('keep',dict(reason='tekrar'))
    def test_archive_search_ister(self):
        r,_=self.hazir()
        with self.assertRaises(ValueError):r.call('archive',dict(reason='eski'))
        r.call('search',dict(query='',page='1'))
        self.assertEqual(r.call('archive',dict(reason='eski'))['status'],'staged')
        self.assertEqual(r.karar_metni,'arsiv')
    def test_edit_baslik_ozet(self):
        r,n=self.hazir(yukle='her-zaman')
        self.assertEqual(r.call('edit',self.edit(title='Kısa başlık',ozet='Kısa özet'))['status'],'staged')
        self.assertEqual(r.karar_metni,'kisalt')
        yeni=r.duzenleme()
        ob_,govde=notlar.parse(yeni)
        self.assertEqual((ob_['title'],ob_['ozet']),('Kısa başlık','Kısa özet'))
        self.assertEqual(govde.count('# Kısa başlık\n'),1)
        self.assertNotIn('# Eski başlık',yeni)
        eski_ob,_=notlar.parse(self.metin(n))
        for k in eski_ob:
            if k not in('title','ozet'):self.assertEqual(ob_[k],eski_ob[k])
        self.assertEqual(set(ob_),set(eski_ob))
    def test_edit_arandiginda_ozet_reddedilir(self):
        r,_=self.hazir()
        with self.assertRaises(ValueError):r.call('edit',self.edit(ozet='x'))
    def test_edit_gecersiz_baslik(self):
        r,_=self.hazir()
        self.assertEqual(r.call('edit',self.edit(title='b'*81))['status'],'invalid_title')
        self.assertIsNone(r.decision)
    def test_edit_degisiklik_ister(self):
        r,_=self.hazir()
        with self.assertRaises(ValueError):r.call('edit',self.edit())
        with self.assertRaises(ValueError):r.call('edit',self.edit(old='Birinci'))
        with self.assertRaises(ValueError):r.call('edit',self.edit(title='Eski başlık'))
    def test_edit_on_bilgiye_dokunamaz(self):
        r,_=self.hazir(yukle='her-zaman')
        with self.assertRaises(ValueError):r.call('edit',self.edit(old='"yukle": "her-zaman"',new='"yukle": "arandiginda"'))
        with self.assertRaises(ValueError):r.call('edit',self.edit(old='---\n\n# Eski başlık',new='x'))
    def test_edit_govdenin_tamami_reddedilir(self):
        r,n=self.hazir()
        with self.assertRaises(ValueError):r.call('edit',self.edit(old=n.govde,new='kısa'))
    def test_edit_uzun_parca_kabul(self):
        uzun='\n\n'.join(f'Paragraf {i} '+'a'*100 for i in range(60))
        r,n=self.hazir(govde='# Eski başlık\n\n'+uzun+'\n\nSon.\n')
        self.assertGreater(len(uzun),3000)
        self.assertEqual(r.call('edit',self.edit(old=uzun,new='Kısa.'))['status'],'staged')
        self.assertIn('Kısa.',r.duzenleme())
        self.assertNotIn('Paragraf 3 ',r.duzenleme())
    def test_edit_tek_ve_birebir(self):
        r,_=self.hazir(govde='# Eski başlık\n\ntekrar\n\ntekrar\n\nbenzersiz\n')
        with self.assertRaises(ValueError):r.call('edit',self.edit(old='tekrar',new='x'))
        self.assertEqual(r.call('edit',self.edit(old='benzersiz',new='x'))['status'],'staged')
    def test_crlf_notta_govde_kisaltma(self):
        p=self.v/'notes/a.md'
        p.parent.mkdir(parents=True,exist_ok=True)
        metin=ob(title='Eski başlık',kapsam='proje',proje=str(self.cwd),yukle='arandiginda',durum='etkin').replace('\n','\r\n')
        p.write_bytes((metin+'# Eski başlık\r\n\r\nBir\r\nİki\r\n\r\nSon\r\n').encode())
        r=gece.GeceReview(self.root,notlar.oku(self.v,'notes/a.md'));self.oku(r)
        okunan=r.call('read',dict(id=r.hedef_ref,page='1'))['text']
        old=okunan[okunan.index('Bir'):okunan.index('Son')]
        self.assertIn('\r\n',old)
        self.assertEqual(r.call('edit',self.edit(old=old,new='Tek\n\n'))['status'],'staged')
        yeni=r.duzenleme()
        self.assertIn('Tek\r\n\r\nSon',yeni)
        self.assertEqual(yeni.replace('\r\n','').count('\n'),0)
    def test_baslik_ve_govde_ayni_kararda(self):
        r,_=self.hazir()
        old='# Eski başlık\n\nBirinci paragraf.'
        self.assertEqual(r.call('edit',self.edit(title='Yeni başlık',old=old,new='# Yeni başlık\n\nKısa.'))['status'],'staged')
        yeni=r.duzenleme()
        self.assertEqual(yeni.count('# Yeni başlık'),1)
        self.assertNotIn('# Eski başlık',yeni)
        self.assertIn('Kısa.',yeni)
    def test_hedef_gorunurluk(self):
        self.yaz('notes/b.md',ob(title='Başka proje',kapsam='proje',proje=str(self.cwd))+'diger\n')
        r,n=self.kur()
        self.assertEqual(r.cwd,self.cwd)
        self.assertEqual(r.refs[r.hedef_ref][0],'project')
        g=self.gece_notu('notes/g.md','arandiginda','# Genel\n\ngenel not\n',title='Genel',kapsam='genel',proje=None)
        rg=gece.GeceReview(self.root,g)
        self.assertEqual(rg.refs[rg.hedef_ref][0],'global')
        self.assertTrue(rg.yalniz_genel)
        rows=rg.call('search',dict(query='',page='1'))['rows']
        self.assertEqual([x['scope'] for x in rows],['global'])
    def test_hedef_bulunamazsa_hata(self):
        n=self.gece_notu('notes/x.md','arandiginda','x\n',proje=str(self.home/'baska'))
        with self.assertRaises(gece.GeceHatasi):gece.GeceReview(self.root,n)

def portal_tools():
    return yonet.portal.TOOLS

if __name__=='__main__':unittest.main()
