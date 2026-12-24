import sys, os, json, fcntl, hashlib, unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
from tests.test_yonet import Taban, ob
import notlar, yonet, gece, kes, gece_kayit, istemci

class Gece(Taban):
    def setUp(self):
        super().setUp()
        self.tercih=mock.patch.object(yonet,'tercih_denetle').start()
        self.addCleanup(mock.patch.stopall)
        self.simdi=datetime.now().astimezone()
        self.cagrilar=[]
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
    def test_bosluklu_tire_degismez_sayilir(self):
        r,_=self.hazir(yukle='her-zaman')
        with self.assertRaises(ValueError):r.call('edit',self.edit(title=' - ',ozet=' - '))
        self.assertEqual(r.call('edit',self.edit(title=' - ',ozet='Yeni özet'))['status'],'staged')
        ob_,_=notlar.parse(r.duzenleme())
        self.assertEqual((ob_['title'],ob_['ozet']),('Eski başlık','Yeni özet'))
        r,_=self.hazir(yukle='her-zaman')
        self.assertEqual(r.call('edit',self.edit(title='Yeni b',ozet=' - '))['status'],'staged')
        ob_,_=notlar.parse(r.duzenleme())
        self.assertEqual((ob_['title'],ob_['ozet']),('Yeni b','Eski özet'))
    def test_ozet_satir_sonu_reddedilir(self):
        for ozet in ('bir\niki','bir\riki'):
            r,_=self.hazir(yukle='her-zaman')
            with self.assertRaises(ValueError):r.call('edit',self.edit(ozet=ozet))
    def test_duzenleme_verilen_metinden_hesaplanir(self):
        r,n=self.hazir()
        r.call('edit',self.edit(old='Birinci paragraf.',new='Kısa.'))
        metin=self.metin(n)
        n.yol.write_text(metin+'\nek\n',encoding='utf-8')
        self.assertIn('Kısa.',r.duzenleme(metin))
        self.assertNotIn('\nek\n',r.duzenleme(metin))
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

    # --- gece koşusu ---
    def karar(self,ne,**k):
        """Sahte danis: tüm sayfaları okur, ara, kararı verir."""
        def d(review,payload):
            self.cagrilar.append(payload)
            self.oku(review)
            review.call('search',dict(query='',page='1'))
            if ne=='keep':review.call('keep',dict(reason='gerek yok'))
            elif ne=='edit':review.call('edit',self.edit(old='Birinci paragraf.',new='Kısa.'))
            else:review.call('archive',dict(reason='eski'))
            if 'sonra' in k:k['sonra'](review)
            return 'ok'
        return d
    def kos(self,danis,**k):
        return gece.kos(self.root,self.simdi,danis=danis,**k)
    def satirlar(self):
        return [r for r in gece_kayit.satirlar(self.root) if r.get('tur')!='ozet']
    def sha(self,n):
        return hashlib.sha256(n.yol.read_bytes()).hexdigest()

    def test_kos_tercih_denetler(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.kos(self.karar('keep'))
        self.tercih.assert_called_once_with(self.root)
    def test_kos_dokunma_kaydi(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        once=self.metin(n)
        self.kos(self.karar('keep'))
        self.assertEqual(self.metin(n),once)
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum'],s['sonuc_sha'],s['eski_dosya']),('dokunma','uygulandi',s['eski_sha'],None))
        self.assertEqual(set(s),{'id','zaman','kosu','kimlik','karar','gerekce','eski_sha','sonuc_sha','eski_dosya','durum'})
    def test_kos_kisaltma_uygulanir_ve_eski_saklanir(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n\nİkinci paragraf.\n')
        eski=n.yol.read_bytes()
        sayi=self.kos(self.karar('edit'))
        self.assertEqual(sayi['kisalt'],1)
        yeni=self.metin(n)
        self.assertIn('Kısa.',yeni);self.assertNotIn('Birinci',yeni)
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum']),('kisalt','uygulandi'))
        self.assertEqual((self.root/s['eski_dosya']).read_bytes(),eski)
        self.assertEqual(oct((self.root/s['eski_dosya']).stat().st_mode&0o777),'0o600')
        self.assertEqual(s['sonuc_sha'],self.sha(n));self.assertEqual(s['eski_sha'],hashlib.sha256(eski).hexdigest())
    def test_donukken_gece_dizini_acilmaz(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        kes.dondur(self.root)
        sayi=self.kos(self.karar('keep'))
        self.assertEqual(sayi['durduruldu'],1)
        self.assertFalse((self.root/'state/gece').exists())
    def test_kos_arsiv(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.kos(self.karar('archive'))
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,'notes/a.md')))
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum'],s['sonuc_sha']),('arsiv','uygulandi',self.sha(n)))
        self.assertTrue((self.root/s['eski_dosya']).exists())
    def test_okuma_sonrasi_degisen_not_atlanir(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        def sonra(review):
            with n.yol.open('ab') as f:f.write(b'\nek\n')
        sayi=self.kos(self.karar('edit',sonra=sonra))
        self.assertEqual(sayi['atlanan'],1)
        s,=self.satirlar()
        self.assertEqual(s['durum'],'atlandi')
        self.assertTrue(self.metin(n).endswith('ek\n'));self.assertIn('Birinci',self.metin(n))
        self.assertEqual([x.kimlik for x in gece_kayit.adaylar(self.root,self.simdi)],[n.kimlik])
    def test_karar_oncesi_degisen_not_hata(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        def d(review,payload):
            self.oku(review)
            with n.yol.open('ab') as f:f.write(b'ek\n')
            review.call('keep',dict(reason='x'))
            return 'ok'
        self.assertEqual(self.kos(d)['hata'],1)
        self.assertEqual(self.satirlar()[0]['durum'],'hata')
    def test_kilit_mesgulse_atlandi_kosu_surer(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        with (self.root/'write.lock').open('a') as l:
            fcntl.flock(l,fcntl.LOCK_EX)
            sayi=self.kos(self.karar('archive'),kilit_bekle=0)
        self.assertEqual((sayi['atlanan'],sayi['taranan']),(2,2))
        self.assertEqual([r['durum'] for r in self.satirlar()],['atlandi','atlandi'])
        self.assertEqual(len(self.cagrilar),2)
    def test_kota_kosuyu_durdurur(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        def d(review,payload):
            self.cagrilar.append(payload);return 'quota'
        sayi=self.kos(d)
        self.assertEqual(len(self.cagrilar),1)
        self.assertEqual((sayi['kota'],[r['durum'] for r in self.satirlar()]),(1,['kota']))
    def test_hata_kosuyu_durdurmaz(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        def d(review,payload):
            self.cagrilar.append(payload)
            if len(self.cagrilar)==1:raise RuntimeError('gizli metin')
            return self.karar('keep')(review,payload)
        sayi=self.kos(d)
        self.assertEqual((sayi['hata'],sayi['dokunma']),(1,1))
        h=next(r for r in self.satirlar() if r['durum']=='hata')
        self.assertEqual(h['gerekce'],'RuntimeError')
    def test_dondurma_basta_hicbir_sey_yazmaz(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        kes.dondur(self.root)
        sayi=self.kos(self.karar('keep'))
        self.assertEqual(sayi['durduruldu'],1)
        self.assertEqual(self.cagrilar,[])
        self.assertFalse((self.root/'state/gece/kararlar.jsonl').exists())
    def test_dondurma_dokunmada_durduruldu(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        sayi=self.kos(self.karar('keep',sonra=lambda r:kes.dondur(self.root)))
        self.assertEqual((sayi['durduruldu'],sayi['dokunma'],len(self.cagrilar)),(1,0,1))
        self.assertEqual(gece_kayit.satirlar(self.root),[])
    def test_dondurma_uygulamada_durduruldu(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        once=self.metin(n)
        sayi=self.kos(self.karar('edit',sonra=lambda r:kes.dondur(self.root)))
        self.assertEqual((sayi['durduruldu'],sayi['kisalt'],len(self.cagrilar)),(1,0,1))
        self.assertEqual(self.metin(n),once)
        self.assertEqual(gece_kayit.satirlar(self.root),[])
    def test_hassas_not_private(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        with mock.patch.object(yonet,'safe',side_effect=yonet.Sensitive):
            sayi=self.kos(self.karar('keep'))
        self.assertEqual((sayi['private'],self.cagrilar),(1,[]))
        s,=self.satirlar()
        self.assertEqual((s['durum'],s['karar'],s['eski_dosya']),('private',None,None))
        self.assertEqual((s['eski_sha'],s['sonuc_sha']),(self.sha(n),self.sha(n)))
        self.assertFalse((self.root/'state/gece/eski').exists())
    def test_ozet_satiri(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        sayi=self.kos(self.karar('keep'))
        o=gece_kayit.satirlar(self.root)[-1]
        self.assertEqual((o['tur'],o['sayilar']),('ozet',sayi))
        self.assertEqual(set(o),{'id','zaman','kosu','tur','sayilar'})
        self.assertEqual(sayi,dict(taranan=1,dokunma=1,kisalt=0,arsiv=0,atlanan=0,kota=0,hata=0,private=0,durduruldu=0))
    def test_ikinci_kosu_ayni_notu_acmaz(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        self.kos(self.karar('keep'));self.assertEqual(len(self.cagrilar),1)
        self.kos(self.karar('keep'));self.assertEqual(len(self.cagrilar),1)
    def test_gece_kilidi_tek_kosu(self):
        with (gece_kayit.dizin(self.root)/'gece.lock').open('a') as l:
            fcntl.flock(l,fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):self.kos(self.karar('keep'))
    def test_kisaltma_tek_tam_not_duzenlemesi(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        eski=self.metin(n);gorulen=[]
        gercek=gece.engine
        def sahte(root,args,payload=None,**k):
            if args[0]=='note-edit':gorulen.append(payload)
            return gercek(root,args,payload,**k)
        with mock.patch.object(gece,'engine',sahte):self.kos(self.karar('edit'))
        e,=gorulen
        self.assertEqual(len(e['edits']),1)
        self.assertEqual(e['edits'][0]['old'],eski)
        self.assertEqual(e['expected_sha256'],hashlib.sha256(eski.encode()).hexdigest())
    def test_kos_cwd_degismez(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        once=Path.cwd();onceos=os.getcwd()
        self.kos(self.karar('keep'))
        self.assertEqual((Path.cwd(),os.getcwd()),(once,onceos))

    def _gercek_engine_sync_patlar(self,modul=None):
        modul=modul or gece
        gercek=modul.engine
        def sahte(root,args,payload=None,**k):
            if args[0]=='sync':raise RuntimeError('sync')
            return gercek(root,args,payload,**k)
        return mock.patch.object(modul,'engine',sahte)
    def test_yazimdan_sonra_hata_geri_alinabilir_satir_birakir(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        eski=n.yol.read_bytes()
        with self._gercek_engine_sync_patlar():sayi=self.kos(self.karar('edit'))
        self.assertEqual(sayi['hata'],1)
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum'],s['gerekce']),('kisalt','hata','RuntimeError'))
        self.assertEqual((self.root/s['eski_dosya']).read_bytes(),eski)
        self.assertNotEqual(n.yol.read_bytes(),eski)
        self.assertEqual(s['sonuc_sha'],self.sha(n))
    def test_arsiv_flip_sync_hatasi_satir_birakir(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        eski=n.yol.read_bytes()
        with self._gercek_engine_sync_patlar(yonet):self.kos(self.karar('archive'))
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum']),('arsiv','hata'))
        self.assertEqual((self.root/s['eski_dosya']).read_bytes(),eski)
        self.assertEqual(s['sonuc_sha'],self.sha(n))
    def test_yazim_sirasinda_dondurma_kaydi_bastirmaz(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        self.gece_notu('notes/b.md','arandiginda','# Başka\n\ny\n',title='Başka')
        gercek=gece.engine
        def sahte(root,args,payload=None,**k):
            r=gercek(root,args,payload,**k)
            if args[0]=='note-edit':kes.dondur(root)
            return r
        with mock.patch.object(gece,'engine',sahte):sayi=self.kos(self.karar('edit'))
        self.assertEqual((sayi['durduruldu'],len(self.cagrilar)),(1,1))
        s,=self.satirlar()
        self.assertEqual((s['durum'],s['karar']),('uygulandi','kisalt'))
        self.assertTrue(s['eski_dosya']);self.assertEqual(s['sonuc_sha'],self.sha(n))

    # --- geri alma ---
    def uygulanmis(self,ne,**kw):
        n=self.gece_notu('notes/a.md','arandiginda',kw.pop('govde','# Eski başlık\n\nBirinci paragraf.\n\nİkinci paragraf.\n'))
        eski=n.yol.read_bytes()
        self.kos(self.karar(ne,**kw))
        s,=self.satirlar()
        return n,eski,s
    def test_kisaltma_geri_alinir(self):
        n,eski,s=self.uygulanmis('edit')
        once=self.sha(n)
        r=gece.geri_al(self.root,s['id'])
        self.assertEqual(n.yol.read_bytes(),eski)
        self.assertEqual(set(r),{'id','zaman','kosu','kimlik','karar','gerekce','eski_sha','sonuc_sha','eski_dosya','durum','ref'})
        self.assertEqual((r['karar'],r['durum'],r['ref'],r['gerekce'],r['kosu'],r['eski_dosya']),('kisalt','geri_alindi',s['id'],'sahip geri aldı',None,None))
        self.assertEqual((r['eski_sha'],r['sonuc_sha'],r['kimlik']),(once,self.sha(n),n.kimlik))
        self.assertEqual(gece_kayit.satirlar(self.root)[-1],r)
    def test_arsiv_geri_alinir(self):
        n,eski,s=self.uygulanmis('archive')
        r=gece.geri_al(self.root,s['id'])
        self.assertFalse(notlar.arsivde(notlar.oku(self.v,'notes/a.md')))
        self.assertEqual((r['karar'],r['durum'],r['ref']),('arsiv','geri_alindi',s['id']))
        self.assertEqual(r['sonuc_sha'],self.sha(n))
    def test_ikinci_geri_alma_reddedilir(self):
        n,eski,s=self.uygulanmis('edit')
        gece.geri_al(self.root,s['id'])
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Bu kayıt zaten geri alındı.')
    def test_kayit_bulunamadi(self):
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,'yok')
        self.assertEqual(str(c.exception),'Kayıt bulunamadı.')
    def test_sonradan_degisen_geri_alinmaz(self):
        n,eski,s=self.uygulanmis('edit')
        with n.yol.open('ab') as f:f.write(b'\nek\n')
        degismis=n.yol.read_bytes()
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Not sonradan değişti; geri alınamaz.')
        self.assertEqual(n.yol.read_bytes(),degismis)
    def test_arsivden_cikan_not_geri_alinmaz(self):
        n,eski,s=self.uygulanmis('archive')
        yonet.flip(self.root,'restore',{n.kimlik:self.sha(n)})
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Not arşivde değil; geri alınamaz.')
    def test_arsivde_olmayan_ayni_sha_reddedilir(self):
        n,eski,s=self.uygulanmis('archive')
        with mock.patch.object(notlar,'arsivde',return_value=False):
            with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Not arşivde değil; geri alınamaz.')
    def test_dokunma_geri_alinmaz(self):
        n,eski,s=self.uygulanmis('keep')
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Yalnız uygulanmış kısaltma ve arşiv geri alınır.')
    def test_hata_satiri_geri_alinir(self):
        n=self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nBirinci paragraf.\n')
        eski=n.yol.read_bytes()
        with self._gercek_engine_sync_patlar():self.kos(self.karar('edit'))
        s,=self.satirlar()
        self.assertEqual(s['durum'],'hata')
        r=gece.geri_al(self.root,s['id'])
        self.assertEqual(n.yol.read_bytes(),eski)
        self.assertEqual((r['karar'],r['durum'],r['ref']),('kisalt','geri_alindi',s['id']))
    def test_yazimsiz_hata_satiri_geri_alinmaz(self):
        self.gece_notu('notes/a.md','arandiginda','# Eski başlık\n\nx\n')
        def d(review,payload):raise RuntimeError('x')
        self.kos(d)
        s,=self.satirlar()
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),'Yalnız uygulanmış kısaltma ve arşiv geri alınır.')
    def test_geri_alma_donukken_reddedilir(self):
        n,eski,s=self.uygulanmis('edit')
        kes.dondur(self.root)
        with self.assertRaises(gece.GeriHatasi) as c:gece.geri_al(self.root,s['id'])
        self.assertEqual(str(c.exception),kes.DONDURMA_METNI)
        self.assertNotEqual(n.yol.read_bytes(),eski)
    def test_geri_alinan_sonraki_gece_acilmaz(self):
        n,eski,s=self.uygulanmis('edit')
        self.simdi=self.simdi.replace(year=self.simdi.year+1)
        gece.geri_al(self.root,s['id'])
        self.assertEqual([x.kimlik for x in gece_kayit.adaylar(self.root,self.simdi)],[])
    def _buyuk_geri_alinir(self,nl):
        parcalar=[f'Paragraf {i} '+'a'*200 for i in range(200)]
        govde=nl.join(['# Eski başlık','']+[x+nl for x in parcalar])
        yol=self.v/'notes/a.md'
        yol.parent.mkdir(parents=True,exist_ok=True)
        meta=ob(title='Eski başlık',kapsam='proje',proje=str(self.cwd),yukle='arandiginda',durum='etkin').replace('\n',nl)
        yol.write_bytes((meta+govde).encode())
        n=notlar.oku(self.v,'notes/a.md')
        eski=n.yol.read_bytes()
        self.assertGreater(len(eski),32*1024)
        def d(review,payload):
            self.oku(review)
            review.call('search',dict(query='',page='1'))
            review.call('edit',self.edit(old=parcalar[3]+nl.replace('\r\n','\n'),new='Kısa.\n'))
            return 'ok'
        self.kos(d)
        s,=self.satirlar()
        self.assertEqual((s['karar'],s['durum']),('kisalt','uygulandi'))
        self.assertNotEqual(n.yol.read_bytes(),eski)
        gece.geri_al(self.root,s['id'])
        self.assertEqual(n.yol.read_bytes(),eski)
    def test_buyuk_ve_crlf_not_geri_alinir(self):
        self._buyuk_geri_alinir('\r\n')
    def test_buyuk_lf_not_geri_alinir(self):
        self._buyuk_geri_alinir('\n')

def portal_tools():
    return yonet.portal.TOOLS

if __name__=='__main__':unittest.main()
