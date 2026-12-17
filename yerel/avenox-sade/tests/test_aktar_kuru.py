import sys, os, re, json, shutil, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import kes, aktar, aktar_model as am

SAHTE_ANAHTAR='sk-'+'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8'
ESKI=1767225600.0  # 2026-01-01, eşiğin öncesi

def tamam(liste):return (0,json.dumps(liste,ensure_ascii=False),'')

class Sahte:
    """Sahte model: sistem istemine göre not ya da kasa yanıtı üretir, girdileri kaydeder."""
    def __init__(self,notlar=None,kasa=None):
        self.notlar=notlar or (lambda g:{'karar':'arsiv'})
        self.kasa=kasa or (lambda g:{'kurallar':[]})
        self.girdiler=[];self.cagri=0
    def __call__(self,sistem,girdi):
        self.cagri+=1
        liste=json.loads(girdi)
        yanit=[]
        for g in liste:
            f=self.notlar if sistem==am.SISTEM_NOT else self.kasa
            yanit.append({'id':g['id'],**f(g)})
        self.girdiler.append((sistem,liste))
        return tamam(yanit)
    def not_girdileri(self):
        return [g for s,l in self.girdiler if s==am.SISTEM_NOT for g in l]
    def kasa_girdileri(self):
        return [g for s,l in self.girdiler if s==am.SISTEM_KASA for g in l]

def her_zaman(baslik='Kural',ozet='kısa kural'):
    return {'karar':'ekle','yukle':'her-zaman','kapsam':'genel','baslik':baslik,'ozet':ozet,'hedef':None,'ekle_metni':None,'gerekce':'g'}

class Taban(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.root,True)
        self.claude=self.root/'claude';self.kasa=self.root/'kasa';self.hedef=self.root/'bekci';self.rapor=self.root/'rapor'
        self.claude.mkdir();self.kasa.mkdir();self.hedef.mkdir()
        kes.dondur(self.hedef)
        self.k=aktar.Kaynaklar(self.claude,self.kasa)
    def yaz(self,yol,metin):
        yol=Path(yol);yol.parent.mkdir(parents=True,exist_ok=True)
        yol.write_text(metin,encoding='utf-8');return yol
    def claude_not(self,klasor,ad,metin,eski=True):
        f=self.yaz(self.claude/klasor/'memory'/ad,metin)
        if eski:os.utime(f,(ESKI,ESKI))
        return f
    def kuru(self,sahte,parti='t1',**kw):
        r=aktar.kuru(self.k,self.hedef,self.rapor,parti,calistir=sahte,kok=self.root/'fs',**kw)
        return r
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

class Giris(Taban):
    def test_hedef_doluysa_durur(self):
        self.yaz(self.hedef/'vault/knowledge/concepts/x.md','x')
        with self.assertRaises(aktar.HedefDoluHatasi) as c:self.kuru(Sahte())
        self.assertIn('knowledge/concepts/x.md',str(c.exception))
        self.assertFalse(self.rapor.exists())
    def test_dondurma_yoksa_durur(self):
        kes.coz(self.hedef)
        with self.assertRaises(aktar.DondurmaYokHatasi):self.kuru(Sahte())

class Paket(unittest.TestCase):
    def test_kesme_ve_bolme(self):
        og=[{'id':str(i),'metin':'x'*5000,'adaylar':[{'kimlik':'wiki/a.md','metin':'y'*4000}]} for i in range(5)]
        p=am.paketler(og,sinir_karakter=10000,en_cok=80)
        self.assertGreater(len(p),1)
        self.assertEqual(sum(len(x) for x in p),5)
        for x in p:
            for o in x:
                self.assertEqual(len(o['metin']),3000)
                self.assertEqual(len(o['adaylar'][0]['metin']),3000)
    def test_ic_cit_iceren_cit_paketi_dusmez(self):
        yanit='```json\n[{"id":"a","karar":"ekle","ekle_metni":"ornek:\\n```\\nx\\n```"}]\n```'
        self.assertEqual(am._dizi(yanit)[0]['id'],'a')
    def test_en_cok(self):
        og=[{'id':str(i),'metin':'a'} for i in range(7)]
        self.assertEqual([len(x) for x in am.paketler(og,en_cok=3)],[3,3,1])
    def test_stream_json_ve_cit(self):
        def sahte(s,g):
            ev=[{'type':'system','subtype':'init'},{'type':'result','is_error':False,'result':'```json\n[{"id":"a","karar":"arsiv"}]\n```'}]
            return 0,'\n'.join(json.dumps(e) for e in ev),''
        r=am.siniflandir_not([{'id':'a','kova':'b','metin':'x'}],calistir=sahte)
        self.assertEqual(r[0]['karar'],'arsiv')

class Model(Taban):
    def test_sirli_claude_notu_modele_gitmez(self):
        self.claude_not('-p','s.md','---\nname: s\n---\nanahtar '+SAHTE_ANAHTAR+' kalmali\n')
        self.claude_not('-p','t.md','---\nname: t\n---\ntemiz\n')
        s=Sahte();rapor=self.kuru(s)
        self.assertNotIn('kalmali',json.dumps(s.girdiler,ensure_ascii=False))
        self.assertNotIn(SAHTE_ANAHTAR,json.dumps(s.girdiler))
        self.assertEqual([g['id'] for g in s.not_girdileri()],['-p/t.md'])
        self.assertEqual(self.plan()['ogeler']['-p/s.md']['karar'],'arsiv-maskeli')
        self.assertTrue(any(re.fullmatch(r'- \[ \] -p/s\.md · [1-9]\d* işaret',x) for x in self.bolum(rapor,'Sır')))
    def test_memory_fihristi_modele_gitmez(self):
        self.claude_not('-p','MEMORY.md','- [A](a.md) - kanca\n');self.claude_not('-p','a.md','x')
        s=Sahte();self.kuru(s)
        self.assertEqual([g['id'] for g in s.not_girdileri()],['-p/a.md'])
        self.assertNotIn('MEMORY',json.dumps(s.girdiler))
    def test_c_kovasi_kural_notu_modele_gider(self):
        self.claude_not('-p','kural.md','---\nname: kural\ntype: feedback\n---\nher zaman X\n')
        self.claude_not('-p','proje.md','---\nname: proje\ntype: project\n---\nbir proje\n')
        self.yaz(self.kasa/'wiki/w.md','~/.claude/projects/-p/memory/kural.md ve ~/.claude/projects/-p/memory/proje.md\n')
        s=Sahte();self.kuru(s)
        self.assertEqual([g['id'] for g in s.not_girdileri()],['-p/kural.md'])
        self.assertEqual(s.not_girdileri()[0]['kova'],'c')
        self.assertEqual(self.plan()['ogeler']['-p/proje.md']['karar'],'arsiv')
    def test_c_kovasi_yalniz_arsiv_ya_da_her_zaman(self):
        self.claude_not('-p','k.md','---\ntype: feedback\n---\nx\n')
        self.yaz(self.kasa/'wiki/w.md','~/.claude/projects/-p/memory/k.md\n')
        s=Sahte(notlar=lambda g:{**her_zaman(),'yukle':'arandiginda'});self.kuru(s)
        self.assertEqual(self.plan()['ogeler']['-p/k.md']['karar'],'siniflandirilamadi')
    def test_bozuk_json_siniflandirilamadi(self):
        self.claude_not('-p','a.md','x')
        rapor=self.kuru(lambda s,g:(0,'bu json degil',''))
        self.assertEqual(self.plan()['ogeler']['-p/a.md']['karar'],'siniflandirilamadi')
        self.assertTrue(any('-p/a.md' in x for x in self.bolum(rapor,'Sınıflandırılamayanlar')))
        self.assertFalse(any('-p/a.md' in x for x in self.bolum(rapor,'Arşiv')))
    def test_sayfaya_kat_gecersiz_hedef(self):
        self.yaz(self.kasa/'wiki/concepts/v.md','---\ntitle: V\n---\ngovde\n')
        for ad in ('gecersiz','bos','gecerli'):self.claude_not('-p',ad+'.md','x')
        def f(g):
            if g['id']=='-p/gecersiz.md':hedef,metin='wiki/yok.md','cümle'
            elif g['id']=='-p/bos.md':hedef,metin='wiki/concepts/v.md','  '
            else:hedef,metin='wiki/concepts/v.md','Eklenecek cümle.'
            return {'karar':'sayfaya-kat','yukle':'arandiginda','kapsam':'genel','baslik':'b','ozet':None,'hedef':hedef,'ekle_metni':metin,'gerekce':'g'}
        self.kuru(Sahte(notlar=f))
        o=self.plan()['ogeler']
        self.assertEqual(o['-p/gecersiz.md']['karar'],'siniflandirilamadi')
        self.assertEqual(o['-p/bos.md']['karar'],'siniflandirilamadi')
        self.assertEqual(o['-p/gecerli.md']['karar'],'sayfaya-kat')
    def test_zaten_aday_iletilir(self):
        self.claude_not('-p','k.md','---\nname: k\ntype: feedback\n---\nx\n')
        self.yaz(self.kasa/'wiki/x.md','~/.claude/projects/-p/memory/k.md\n')
        self.yaz(self.kasa/'wiki/y.md','atifsiz sayfa\n')
        s=Sahte(notlar=lambda g:her_zaman('Kural A'));self.kuru(s)
        z={g['id']:g['zaten_aday'] for g in s.kasa_girdileri()}
        self.assertEqual(z,{'wiki/x.md':['Kural A'],'wiki/y.md':[]})
        sistem=[x for x,_ in s.girdiler if x==am.SISTEM_KASA][0]
        self.assertIn('zaten',sistem.lower())
    def test_kural_proje_kapsami(self):
        (self.root/'fs/a/b').mkdir(parents=True)
        self.yaz(self.kasa/'wiki/entities/p.md','~/.claude/projects/-a-b/memory/n1.md\n')
        self.yaz(self.kasa/'wiki/concepts/g.md','~/.claude/projects/-a-b/memory/n1.md\n')
        kural=lambda g:{'kurallar':[{'baslik':'K','kural_metni':'M','ozet':'ö','kapsam':'proje'}]}
        self.kuru(Sahte(kasa=kural))
        o=self.plan()['ogeler']
        p=o['wiki/entities/p.md#0'];g=o['wiki/concepts/g.md#0']
        self.assertEqual((p['kapsam'],p['proje']),('proje',str(self.root/'fs/a/b')))
        self.assertEqual((g['kapsam'],g['proje']),('genel',None))
    def test_kota_durur(self):
        self.claude_not('-p','a.md','x')
        with self.assertRaises(am.KotaHatasi):self.kuru(lambda s,g:(1,'','API Error 429'))
        self.assertFalse(self.rapor.exists())
        self.assertEqual(list((self.hedef/'state').glob('aktarim-*')),[])
    def test_not_icindeki_limit_kota_sayilmaz(self):
        self.claude_not('-p','a.md','x')
        self.kuru(lambda s,g:(0,'[{"id":"-p/a.md","karar":"arsiv","gerekce":"limit quota 429"}]',''))
        self.assertEqual(self.plan()['ogeler']['-p/a.md']['karar'],'arsiv')

class Rapor(Taban):
    def test_30_sinir(self):
        for i in range(35):self.claude_not('-p','n%02d.md'%i,'x')
        rapor=self.kuru(Sahte(notlar=lambda g:her_zaman('B'+g['id'],'özet '+g['id'])))
        onay=[x for x in self.bolum(rapor,'Her zaman') if x.startswith('- [ ] ')]
        sigmadi=[x for x in self.bolum(rapor,'Aday ama') if x.startswith('- ')]
        self.assertEqual((len(onay),len(sigmadi)),(30,5))
        pl=self.plan()
        self.assertEqual((len(pl['her_zaman_onay']),len(pl['her_zaman_sigmadi'])),(30,5))
    def test_sigmayanlar_isaretlenebilir_satir(self):
        for i in range(35):self.claude_not('-p','n%02d.md'%i,'x')
        rapor=self.kuru(Sahte(notlar=lambda g:her_zaman('B'+g['id'],'özet '+g['id'])))
        b=self.bolum(rapor,'Aday ama')
        self.assertEqual(len([x for x in b if x.startswith('- [ ] ')]),5)
    def test_wiki_hassas_klasor_elemede_listelenir(self):
        self.yaz(self.kasa/'wiki/password-vault/x.md','---\ntitle: X\n---\ngovde\n')
        rapor=self.kuru(Sahte())
        self.assertTrue(any(x.startswith('- wiki/password-vault/x.md · hassas-klasor') for x in self.bolum(rapor,'Motor eleme')))
    def test_siralama_claude_once_sonra_yeni(self):
        self.claude_not('-p','eski.md','x');self.yaz(self.kasa/'wiki/w.md','govde\n')
        f=self.claude_not('-p','yeni.md','x');os.utime(f,(ESKI+500,ESKI+500))
        os.utime(self.kasa/'wiki/w.md',(ESKI+9999,)*2)
        self.kuru(Sahte(notlar=lambda g:her_zaman('B'+g['id']),kasa=lambda g:{'kurallar':[{'baslik':'K','kural_metni':'M','ozet':'ö','kapsam':'genel'}]}))
        self.assertEqual(self.plan()['her_zaman_onay'],['-p/yeni.md','-p/eski.md','wiki/w.md#0'])
    def test_rapor_satir_bicimi_ve_izin(self):
        self.claude_not('-p','s.md','---\nname: s\n---\n'+SAHTE_ANAHTAR+'\n')
        self.claude_not('-p','a.md','x')
        self.yaz(self.kasa/'wiki/emekli.md','---\nstatus: superseded\n---\neski\n')
        self.yaz(self.kasa/'wiki/gizli.md','---\nvisibility: private\n---\ngizli\n')
        self.yaz(self.kasa/'.raw/x.pdf','')
        (self.kasa/'.raw/x.pdf').write_bytes(bytes([0xff,0xfe,0x00,0x80,0xc3,0x28])*50)
        s=Sahte(notlar=lambda g:her_zaman('B','bir ozet'))
        rapor=self.kuru(s)
        b=self.bolumler(rapor)
        self.assertEqual(list(b),['Sayılar','Her zaman adayları','Sır nedeniyle maskelenenler','Emekli/gizli işaretli kasa sayfaları','Motor eleme koşuluna takılanlar','Ekle / sayfaya kat','Sınıflandırılamayanlar','İkili ham dosyalar (süzülmedi)','Arşiv (klasör bazında sayı)','Aday ama sığmadı'])
        self.assertIn('- [ ] -p/a.md · bir ozet',b['Her zaman adayları'])
        self.assertTrue(any(re.fullmatch(r'- \[ \] -p/s\.md · \d+ işaret',x) for x in b['Sır nedeniyle maskelenenler']))
        em=[x for x in b['Emekli/gizli işaretli kasa sayfaları'] if x.startswith('- [ ]')]
        self.assertEqual(sorted(em),['- [ ] wiki/emekli.md · superseded · etkin yap','- [ ] wiki/gizli.md · gizli · etkin yap'])
        self.assertIn('- .raw/x.pdf',b['İkili ham dosyalar (süzülmedi)'])
        self.assertTrue(any('Çağrı' in x or 'çağrı' in x for x in b['Sayılar']))
        self.assertTrue(any('Süre' in x for x in b['Sayılar']))
        self.assertEqual(rapor.stat().st_mode&0o777,0o600)
        plan=self.hedef/'state/aktarim-t1-plan.json'
        self.assertEqual(plan.stat().st_mode&0o777,0o600)
        self.assertEqual(self.rapor.stat().st_mode&0o777,0o700)
        self.assertEqual(self.plan()['sha_envanteri']['-p/a.md'],__import__('hashlib').sha256(b'x').hexdigest())
        self.assertNotIn('wiki/emekli.md',json.dumps(s.girdiler))
        self.assertNotIn('wiki/gizli.md',json.dumps(s.girdiler))
    def test_arsiv_klasor_sayisi(self):
        self.claude_not('-p','a.md','x');self.claude_not('-p','b.md','x');self.claude_not('-q','c.md','x')
        rapor=self.kuru(Sahte())
        self.assertEqual(sorted(x for x in self.bolum(rapor,'Arşiv') if x.startswith('- ')),['- -p · 2','- -q · 1'])

class Duzeltme(Taban):
    def test_raw_sirli_dosya_sir_listesinde(self):
        self.yaz(self.kasa/'.raw/sources/s.md','anahtar '+SAHTE_ANAHTAR+'\n')
        self.yaz(self.kasa/'.raw/sources/t.md','temiz\n')
        rapor=self.kuru(Sahte());b=self.bolum(rapor,'Sır')
        self.assertTrue(any(re.fullmatch(r'- \[ \] \.raw/sources/s\.md · [1-9]\d* işaret',x) for x in b))
        self.assertFalse(any('t.md' in x for x in b))
        self.assertIn('.raw/sources/s.md',self.plan()['sirlar'])
    def test_eleme_takilanlar_listelenir(self):
        self.claude_not('-p','g.md','---\nvisibility: private\n---\nx\n')
        self.claude_not('-p','e.md','---\nstatus: superseded\n---\nx\n')
        self.claude_not('-p','t.md','temiz\n')
        s=Sahte();rapor=self.kuru(s)
        b=self.bolum(rapor,'Motor eleme')
        self.assertIn('- -p/g.md · gizli',b);self.assertIn('- -p/e.md · emekli-status',b)
        self.assertFalse(any('t.md' in x for x in b))
        self.assertEqual([g['id'] for g in s.not_girdileri()],['-p/t.md'])
    def test_en_yakin_sayisi_ve_sure(self):
        self.yaz(self.kasa/'wiki/a.md','---\ntitle: A\n---\nbal arısı\n')
        self.claude_not('-p','a.md','x');self.claude_not('-p','b.md','y')
        b=self.bolum(self.kuru(Sahte()),'Sayılar')
        self.assertIn('- en_yakin çağrısı: 2',b)
        self.assertTrue(any(re.fullmatch(r'- en_yakin süresi: \d+\.\d sn',x) for x in b))

class Tur2(Taban):
    def test_fihristte_c_notu_turu_olmadan_her_zaman(self):
        self.claude_not('-p','f.md','tipsiz kural\n')
        self.claude_not('-p','MEMORY.md','- [F](f.md) - kanca\n')
        self.yaz(self.kasa/'wiki/w.md','~/.claude/projects/-p/memory/f.md\n')
        s=Sahte(notlar=lambda g:her_zaman('F'));self.kuru(s)
        self.assertEqual([g['id'] for g in s.not_girdileri()],['-p/f.md'])
        o=self.plan()['ogeler']['-p/f.md']
        self.assertEqual((o['karar'],o['yukle']),('ekle','her-zaman'))
    def test_cit_ic_metinde_cikti_bozulmaz(self):
        ic='Şunu ekle:\n```sh\nls\n```\nbitti'
        yanit=json.dumps([{'id':'a','karar':'sayfaya-kat','yukle':'arandiginda','kapsam':'genel','baslik':'b','ozet':None,'hedef':'wiki/x.md','ekle_metni':ic,'gerekce':'g'}],ensure_ascii=False)
        r=am.siniflandir_not([{'id':'a','kova':'b','metin':'x'}],calistir=lambda s,g:(0,yanit,''))
        self.assertEqual((r[0]['karar'],r[0]['ekle_metni']),('sayfaya-kat',ic))
    def test_hedef_bos_ya_da_wiki_degil(self):
        def yanit(h):
            return lambda s,g:(0,json.dumps([{'id':'a','karar':'sayfaya-kat','yukle':'arandiginda','kapsam':'genel','baslik':'b','ozet':None,'hedef':h,'ekle_metni':'c','gerekce':'g'}]),'')
        for h in ('','notes/x.md',None):
            r=am.siniflandir_not([{'id':'a','kova':'b','metin':'x'}],calistir=yanit(h))
            self.assertEqual(r[0]['karar'],'siniflandirilamadi',h)
        r=am.siniflandir_not([{'id':'a','kova':'b','metin':'x'}],calistir=yanit('wiki/x.md'))
        self.assertEqual(r[0]['karar'],'sayfaya-kat')
    def test_rapor_var_modele_gitmeden_durur(self):
        self.claude_not('-p','a.md','x')
        self.kuru(Sahte())
        s=Sahte()
        with self.assertRaises(aktar.RaporVarHatasi):self.kuru(s)
        self.assertEqual(s.cagri,0)
    def test_sirli_wiki_sayfasi_maskeli_gider(self):
        self.yaz(self.kasa/'wiki/s.md','---\ntitle: S\n---\nanahtar '+SAHTE_ANAHTAR+' bal arısı\n')
        kopyalar=[]
        gercek=am.istemci.engine
        def izle(root,args,*a,**k):
            if args==['sync']:kopyalar.append((Path(root)/'vault/wiki/s.md').read_text(encoding='utf-8'))
            return gercek(root,args,*a,**k)
        self.claude_not('-p','a.md','bal arısı\n')
        s=Sahte()
        with mock.patch.object(am.istemci,'engine',izle),mock.patch.object(aktar.istemci,'engine',izle):
            rapor=self.kuru(s)
        self.assertNotIn(SAHTE_ANAHTAR,json.dumps(s.girdiler))
        self.assertTrue(s.kasa_girdileri())
        self.assertEqual(len(kopyalar),1);self.assertNotIn(SAHTE_ANAHTAR,kopyalar[0])
        self.assertTrue(any(re.fullmatch(r'- \[ \] wiki/s\.md · [1-9]\d* işaret',x) for x in self.bolum(rapor,'Sır')))
    def test_ab_notu_yoksa_motor_calismaz(self):
        self.claude_not('-p','k.md','---\ntype: feedback\n---\nx\n')
        self.yaz(self.kasa/'wiki/w.md','~/.claude/projects/-p/memory/k.md\n')
        cagrilar=[]
        gercek=aktar.istemci.engine
        with mock.patch.object(aktar.istemci,'engine',lambda r,a,*x,**k:cagrilar.append(a) or gercek(r,a,*x,**k)):
            self.kuru(Sahte())
        self.assertEqual(cagrilar,[])

class Gecici(Taban):
    def _izle(self):
        yollar=[];gercek=tempfile.mkdtemp
        def m(*a,**k):
            y=gercek(*a,**k);yollar.append(y);return y
        return yollar,mock.patch.object(aktar.tempfile,'mkdtemp',m)
    def test_gecici_kok_silinir(self):
        self.yaz(self.kasa/'wiki/a.md','---\ntitle: A\n---\nbal arısı\n');self.claude_not('-p','a.md','---\nname: arı\n---\nbal arısı kovan\n')
        yollar,p=self._izle()
        with p:self.kuru(Sahte())
        self.assertTrue(yollar)
        self.assertFalse(any(os.path.exists(y) for y in yollar))
        yollar,p=self._izle()
        with p,self.assertRaises(am.KotaHatasi):self.kuru(lambda s,g:(1,'quota',''),parti='t2')
        self.assertTrue(yollar)
        self.assertFalse(any(os.path.exists(y) for y in yollar))

if __name__=='__main__':unittest.main()
