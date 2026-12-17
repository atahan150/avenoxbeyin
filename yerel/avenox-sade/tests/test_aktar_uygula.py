import sys, os, re, json, fcntl, hashlib, shutil, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import aktar, istemci, notlar, ara
from tests.test_aktar_kuru import Taban, Sahte, her_zaman, SAHTE_ANAHTAR

PROJE='-home-u-proj'
PDF=b'%PDF-1.4\xff\xfe\x00\x01binary\x80\x81'

def ekle(baslik,yukle='arandiginda',ozet=None,kapsam='genel',hedef=None,metin=None,karar='ekle'):
    return {'karar':karar,'yukle':yukle,'kapsam':kapsam,'baslik':baslik,'ozet':ozet,'hedef':hedef,'ekle_metni':metin,'gerekce':'g'}

def agac(kok):
    kok=Path(kok);s={}
    for p in sorted(kok.rglob('*')):
        if p.name in ('write.lock','commit.lock'):continue
        if p.is_file() and 'state' not in p.relative_to(kok).parts:s[p.relative_to(kok).as_posix()]=p.read_bytes()
        elif p.is_dir() and 'state' not in p.relative_to(kok).parts:s[p.relative_to(kok).as_posix()+'/']=None
    return s

class Uyg(Taban):
    def setUp(self):
        super().setUp()
        (self.root/'fs/home/u/proj').mkdir(parents=True)
        istemci.engine(self.hedef,['init'])
        self.proje_yolu=str(self.root/'fs/home/u/proj')
    def uygula(self,parti='t1',**kw):
        return aktar.uygula(self.k,self.hedef,self.rapor,parti,kok=self.root/'fs',**kw)
    def kaynak(self):
        self.claude_not(PROJE,'a.md','---\nname: Ayar A\ndescription: d\ntype: feedback\n---\nGövde A\n')
        self.claude_not(PROJE,'b.md','---\nname: Ayar B\ndescription: d\ntype: user\n---\nGövde B\n')
        self.claude_not(PROJE,'MEMORY.md','- [A](a.md) - kanca\n')
        self.yaz(self.kasa/'wiki/concepts/v.md','---\n{"title": "V"}\n---\nv gövde\n')
        self.yaz(self.kasa/'wiki/concepts/y.md','---\ntitle: Y\nstatus: active\n---\ny gövde\n')
        self.yaz(self.kasa/'.raw/sources/n.txt','ham metin\n')
        (self.kasa/'.raw/x.pdf').parent.mkdir(parents=True,exist_ok=True)
        (self.kasa/'.raw/x.pdf').write_bytes(PDF)
    def modelle(self,**kw):
        def f(g):
            return {'a.md':her_zaman('Ayar A','a özeti'),'b.md':ekle('Ayar B')}.get(g['id'].split('/')[1],{'karar':'arsiv'})
        return Sahte(notlar=kw.get('notlar',f),kasa=kw.get('kasa'))
    def isaretle(self,rapor,*anahtarlar,ozet=None):
        m=Path(rapor).read_text(encoding='utf-8')
        for a in anahtarlar:
            m,n=re.subn(r'^- \[ \] '+re.escape(a)+r' · ',lambda _:'- [x] '+a+' · ',m,flags=re.M)
            self.assertEqual(n,1,a)
        if ozet:
            for a,o in ozet.items():
                m=re.sub(r'^(- \[x\] '+re.escape(a)+r' · ).*$',lambda x:x[1]+o,m,flags=re.M)
        Path(rapor).write_text(m,encoding='utf-8')
    def hazir(self,sahte=None,*isaret,parti='t1',**kw):
        self.kaynak()
        r=self.kuru(sahte or self.modelle(),parti=parti)
        if isaret:self.isaretle(r,*isaret,**kw)
        return r
    def vault(self):return self.hedef/'vault'
    def oku(self,goreli):return notlar.oku(self.vault(),goreli)
    def manifest(self,parti='t1'):
        y=self.hedef/('state/aktarim-%s.jsonl'%parti)
        return [json.loads(s) for s in y.read_text(encoding='utf-8').splitlines()]

class Yazim(Uyg):
    def test_uygula_yazar_ve_manifest(self):
        self.hazir(None,'%s/a.md'%PROJE)
        m=self.uygula()
        self.assertEqual(m,self.hedef/'state/aktarim-t1.jsonl')
        dosyalar=sorted(p.relative_to(self.hedef).as_posix() for p in self.vault().rglob('*') if p.is_file())
        self.assertEqual(sorted(x['yol'] for x in self.manifest()),dosyalar)
        for x in self.manifest():
            self.assertEqual(hashlib.sha256((self.hedef/x['yol']).read_bytes()).hexdigest(),x['sha256'])
            self.assertTrue(x['kaynak'])
        for yol in ('vault/wiki/concepts/v.md','vault/wiki/concepts/y.md','vault/.raw/sources/n.txt','vault/.raw/x.pdf',
                    'vault/arsiv/claude/%s/a.md'%PROJE,'vault/arsiv/claude/%s/MEMORY.md'%PROJE,'vault/notes/Ayar A.md'):
            self.assertTrue((self.hedef/yol).is_file(),yol)
        self.assertFalse((self.vault()/'.beyin-workspaces.json').exists())
        self.assertEqual((self.vault()/'notes/Ayar A.md').stat().st_mode&0o777,0o600)
        self.assertEqual((self.vault()/'notes').stat().st_mode&0o777,0o700)
        self.assertNotIn('arsiv/claude/%s/a.md'%PROJE,[n.kimlik for n in notlar.tara(self.vault())])
        arsiv={n.kimlik:n for n in notlar.tara(self.vault(),arsiv=True)}
        a=arsiv['arsiv/claude/%s/a.md'%PROJE]
        self.assertEqual(a.kapsam,'proje');self.assertEqual(a.proje,self.proje_yolu)
        self.assertEqual(a.on_bilgi['status'],'arsiv');self.assertEqual(a.on_bilgi['kaynak'],['%s/a.md'%PROJE])
        self.assertEqual(a.on_bilgi['aktarim'],'t1')
    def test_arsiv_genel_proje_cozulemediyse(self):
        self.claude_not('-yok-yer','a.md','x\n')
        self.kuru(Sahte())
        self.uygula()
        a=self.oku('arsiv/claude/-yok-yer/a.md')
        self.assertEqual(a.kapsam,'genel');self.assertIsNone(a.proje)
    def test_ayni_dosya_adi_iki_klasor(self):
        self.claude_not('-k1','MEMORY.md','- [x](x.md)\n');self.claude_not('-k2','MEMORY.md','- [y](y.md)\n')
        self.kuru(Sahte());self.uygula()
        self.assertTrue((self.vault()/'arsiv/claude/-k1/MEMORY.md').is_file())
        self.assertTrue((self.vault()/'arsiv/claude/-k2/MEMORY.md').is_file())
    def test_hassas_klasor_sha8(self):
        ad='-home-u-password-vault'
        (self.root/'fs/home/u/password-vault').mkdir(parents=True)
        self.claude_not(ad,'a.md','x\n')
        r=self.kuru(Sahte());self.uygula()
        sha8=hashlib.sha256(ad.encode()).hexdigest()[:8]
        self.assertTrue((self.vault()/('arsiv/claude/%s/a.md'%sha8)).is_file())
        self.assertFalse((self.vault()/'arsiv/claude'/ad).exists())
        self.assertTrue(any(sha8 in s and ad in s for s in self.uyarilar(r)))
        a=self.oku('arsiv/claude/%s/a.md'%sha8)
        self.assertEqual((a.kapsam,a.proje,a.durum),('genel',None,'arsiv'))
    def uyarilar(self,rapor):
        m=Path(rapor).read_text(encoding='utf-8')
        self.assertIn('## Uygulama uyarıları',m)
        return m.split('## Uygulama uyarıları',1)[1].splitlines()
    def test_ikili_raw_birebir(self):
        self.hazir()
        self.uygula()
        self.assertEqual((self.vault()/'.raw/x.pdf').read_bytes(),PDF)
        self.assertEqual((self.vault()/'.raw/sources/n.txt').read_text(),'ham metin\n')
    def test_sir_maskelenir_onayla(self):
        self.kaynak()
        self.yaz(self.kasa/'.raw/sources/s.txt','anahtar '+SAHTE_ANAHTAR+' son\n')
        self.claude_not(PROJE,'s.md','---\nname: s\n---\nanahtar '+SAHTE_ANAHTAR+' kalmali\n')
        r=self.kuru(self.modelle())
        self.isaretle(r,'.raw/sources/s.txt','%s/s.md'%PROJE)
        self.uygula()
        for p in self.vault().rglob('*'):
            if p.is_file():self.assertNotIn(SAHTE_ANAHTAR.encode(),p.read_bytes(),str(p))
        self.assertTrue((self.vault()/'arsiv/claude'/PROJE/'s.md').is_file())
    def test_onaysiz_sir_durur(self):
        self.kaynak()
        self.claude_not(PROJE,'s.md','---\nname: s\n---\nanahtar '+SAHTE_ANAHTAR+' x\n')
        self.kuru(self.modelle())
        with self.assertRaises(aktar.OnayEksikHatasi):self.uygula()
        self.assertEqual(agac(self.vault()),{})
        self.assertFalse((self.hedef/'state/aktarim-t1.jsonl').exists())
    def test_kaynak_degisirse_durur(self):
        self.hazir()
        with (self.claude/PROJE/'memory/b.md').open('ab') as f:f.write(b'ek')
        with self.assertRaises(aktar.KaynakDegistiHatasi) as c:self.uygula()
        self.assertIn('%s/b.md'%PROJE,c.exception.liste)
        self.assertEqual(agac(self.vault()),{})
    def test_dondurma_yoksa_uygula_durur(self):
        self.hazir()
        aktar.kes.coz(self.hedef)
        with self.assertRaises(aktar.DondurmaYokHatasi):self.uygula()
        self.assertEqual(agac(self.vault()),{})
        self.assertFalse((self.hedef/'state/aktarim-t1.jsonl').exists())
        self.assertFalse((self.hedef/'write.lock').exists())
    def test_hedef_doluysa_durur(self):
        self.hazir()
        self.yaz(self.vault()/'notes/x.md','x')
        with self.assertRaises(aktar.HedefDoluHatasi):self.uygula()

class Saglamlik(Uyg):
    def test_govde_tire_ile_baslayan_not(self):
        self.claude_not(PROJE,'b.md','---\nname: Ayar B\n---\n---\nsatır\n')
        self.kuru(self.modelle(notlar=lambda g:ekle('Ayar B') if g['id'].endswith('b.md') else {'karar':'arsiv'}))
        self.uygula()
        b=self.oku('notes/Ayar B.md')
        self.assertEqual(b.baslik,'Ayar B');self.assertIn('satır',b.govde)
    def test_bozuk_on_bilgi_arsivlenir(self):
        self.claude_not(PROJE,'k.md','---\nname: k\nkapanmiyor\n')
        self.yaz(self.kasa/'wiki/concepts/bz.md','---\ntitle: Bz\nkapanmiyor\n')
        r=self.kuru(Sahte());self.uygula()
        a=self.oku('arsiv/claude/%s/k.md'%PROJE)
        self.assertEqual((a.durum,a.on_bilgi['status']),('arsiv','arsiv'))
        self.assertTrue(notlar.arsivde(a))
        w=self.oku('wiki/concepts/bz.md');self.assertEqual(w.on_bilgi['aktarim'],'t1')
        self.assertTrue(any('wiki/concepts/bz.md' in s for s in Yazim.uyarilar(self,r)))
    def test_donusum_hatasinda_hicbir_sey_yazilmaz(self):
        self.hazir()
        gercek=notlar.on_bilgi_yaz;sayac={'n':0}
        def f(*a,**k):
            sayac['n']+=1
            if sayac['n']==4:raise RuntimeError('bozuk')
            return gercek(*a,**k)
        with mock.patch.object(notlar,'on_bilgi_yaz',f):
            with self.assertRaises(RuntimeError):self.uygula()
        self.assertEqual(agac(self.vault()),{})
        self.assertFalse((self.hedef/'state/aktarim-t1.jsonl').exists())

class Notlar(Uyg):
    def test_onaysiz_her_zaman_arandiginda(self):
        def f(g):return {'a.md':her_zaman('Ayar A','a özeti'),'b.md':her_zaman('Ayar B','b özeti')}.get(g['id'].split('/')[1],{'karar':'arsiv'})
        self.hazir(self.modelle(notlar=f),'%s/a.md'%PROJE,ozet={'%s/a.md'%PROJE:'düzeltilmiş özet'})
        self.uygula()
        a=self.oku('notes/Ayar A.md');b=self.oku('notes/Ayar B.md')
        self.assertEqual((a.yukle,a.ozet,a.durum),('her-zaman','düzeltilmiş özet','etkin'))
        self.assertEqual((b.yukle,b.ozet),('arandiginda',None))
        self.assertEqual(a.on_bilgi['kaynak'],['%s/a.md'%PROJE]);self.assertEqual(a.on_bilgi['aktarim'],'t1')
        self.assertIn('Gövde A',a.govde)
    def test_c_ve_kural_yalniz_onayli(self):
        self.kaynak()
        self.claude_not(PROJE,'c1.md','---\nname: C1\ntype: feedback\n---\nc bir\n')
        self.claude_not(PROJE,'c2.md','---\nname: C2\ntype: feedback\n---\nc iki\n')
        self.yaz(self.kasa/'wiki/concepts/at.md','---\ntitle: At\n---\n~/.claude/projects/%s/memory/c1.md ve ~/.claude/projects/%s/memory/c2.md\n'%(PROJE,PROJE))
        def f(g):
            ad=g['id'].split('/')[1]
            return her_zaman('Not '+ad[:-3],'özet '+ad) if ad in ('c1.md','c2.md') else {'karar':'arsiv'}
        def kasa(g):
            if g['id']!='wiki/concepts/y.md':return {'kurallar':[]}
            return {'kurallar':[{'baslik':'Kural Bir','kural_metni':'Bir yap.','ozet':'özet bir','kapsam':'genel'},{'baslik':'Kural Iki','kural_metni':'Iki yap.','ozet':'özet iki','kapsam':'genel'}]}
        r=self.kuru(Sahte(notlar=f,kasa=kasa))
        self.isaretle(r,'%s/c1.md'%PROJE,'wiki/concepts/y.md#0')
        self.uygula()
        self.assertEqual(self.oku('notes/Not c1.md').yukle,'her-zaman')
        self.assertFalse((self.vault()/'notes/Not c2.md').exists())
        k=self.oku('notes/Kural Bir.md')
        self.assertEqual((k.yukle,k.ozet,k.durum),('her-zaman','özet bir','etkin'))
        self.assertIn('Bir yap.',k.govde);self.assertEqual(k.on_bilgi['kaynak'],['wiki/concepts/y.md'])
        self.assertFalse((self.vault()/'notes/Kural Iki.md').exists())
    def test_baslik_cakismasi(self):
        def f(g):return ekle('Aynı') if g['id'].split('/')[1] in ('a.md','b.md') else {'karar':'arsiv'}
        self.hazir(self.modelle(notlar=f))
        self.uygula()
        self.assertTrue((self.vault()/'notes/Aynı.md').is_file());self.assertTrue((self.vault()/'notes/Aynı (2).md').is_file())

class Sayfalar(Uyg):
    def emekli(self):
        self.yaz(self.kasa/'wiki/concepts/e.md','---\ntitle: E\nstatus: superseded\n---\neski gövde\n')
    def test_emekli_sayfa_onayi(self):
        self.emekli()
        self.hazir()
        self.uygula()
        e=self.oku('wiki/concepts/e.md')
        self.assertEqual((e.durum,e.on_bilgi['status'],e.on_bilgi['onceki_status']),('arsiv','arsiv','superseded'))
        self.assertTrue(notlar.arsivde(e))
    def test_emekli_sayfa_onayli(self):
        self.emekli()
        self.kaynak();r=self.kuru(self.modelle());self.isaretle(r,'wiki/concepts/e.md')
        self.uygula()
        e=self.oku('wiki/concepts/e.md')
        self.assertEqual(e.durum,'etkin');self.assertNotIn('status',e.on_bilgi);self.assertEqual(e.on_bilgi['onceki_status'],'superseded')
        self.assertFalse(notlar.arsivde(e))
        self.assertIn('wiki/concepts/e.md',[x['kimlik'] for x in ara.ara(self.hedef,'eski gövde',self.root)])
    def test_sayfaya_kat_arsivlenen_hedef(self):
        self.emekli()
        self.claude_not(PROJE,'k.md','x\n')
        f=lambda g:ekle('Kat','arandiginda',None,'genel','wiki/concepts/y.md','Eklenecek cümle.','sayfaya-kat')
        self.kaynak();r=self.kuru(Sahte(notlar=f))
        yol=self.hedef/'state/aktarim-t1-plan.json'
        plan=json.loads(yol.read_text(encoding='utf-8'))
        for o in plan['ogeler'].values():
            if o.get('karar')=='sayfaya-kat':o['hedef']='wiki/concepts/e.md'
        yol.write_text(json.dumps(plan),encoding='utf-8')
        self.uygula()
        self.assertNotIn('## Aktarımda eklenenler',(self.vault()/'wiki/concepts/e.md').read_text(encoding='utf-8'))
        self.assertTrue(any('wiki/concepts/e.md' in s for s in self.uyarilar(r)))
    uyarilar=Yazim.uyarilar
    def test_sayfaya_kat_ekler(self):
        f=lambda g:ekle('Kat','arandiginda',None,'genel','wiki/concepts/y.md','Eklenecek cümle.','sayfaya-kat')
        self.kaynak();self.kuru(Sahte(notlar=f));self.uygula()
        m=(self.vault()/'wiki/concepts/y.md').read_text(encoding='utf-8')
        self.assertIn('## Aktarımda eklenenler',m);self.assertIn('Eklenecek cümle.',m);self.assertIn('%s/a.md'%PROJE,m)
        self.assertEqual(m.count('## Aktarımda eklenenler'),1)
    def test_json_ve_yaml_on_bilgi_korunur(self):
        self.hazir();self.uygula()
        self.assertTrue((self.vault()/'wiki/concepts/v.md').read_text(encoding='utf-8').startswith('---\n{'))
        y=(self.vault()/'wiki/concepts/y.md').read_text(encoding='utf-8')
        self.assertIn('title: Y',y);self.assertIn('status: active',y)
        self.assertEqual(self.oku('wiki/concepts/y.md').on_bilgi['aktarim'],'t1')

YAML_ZOR={'liste.md':'---\nname: Liste\ntags:\n- a\n- b\n---\nliste gövdesi benzersizalfa\n',
          'blok.md':'---\nname: Blok\ndescription: >\n  uzun açıklama\n  ikinci satır\n---\nblok gövdesi benzersizbeta\n',
          'ic.md':'---\nname: Ic\nmeta:\n  a:\n    b: 1\n---\nic gövdesi benzersizgama\n'}

class YamlZor(Uyg):
    def test_motorun_ayristiramadigi_yaml_arsivde_kalir_ve_dizinlenir(self):
        for ad,m in YAML_ZOR.items():
            self.claude_not(PROJE,ad,m)
            self.yaz(self.kasa/('wiki/concepts/w-'+ad),m.replace('name:','title:'))
        r=self.kuru(Sahte());self.uygula()
        out=istemci.engine(self.hedef,['sync'],timeout=600)
        self.assertEqual(out['conflicts'],[]);self.assertFalse(out.get('warnings'))
        self.assertEqual(out.get('status'),'succeeded')
        for ad,q in (('liste.md','benzersizalfa'),('blok.md','benzersizbeta'),('ic.md','benzersizgama')):
            a=self.oku('arsiv/claude/%s/%s'%(PROJE,ad))
            self.assertTrue(notlar.arsivde(a),ad)
            self.assertEqual(a.on_bilgi['aktarim'],'t1')
            self.assertIn(q,a.govde+json.dumps(a.on_bilgi)+(self.vault()/a.kimlik).read_text(encoding='utf-8'))
            self.assertIn('arsiv/claude/%s/%s'%(PROJE,ad),[x['kimlik'] for x in ara.ara(self.hedef,q,self.root,arsiv=True)],ad)
            kayit=[x['source'] for x in istemci.engine(self.hedef,['context','--list','--limit','32','--',q])['records']]
            self.assertIn('wiki/concepts/w-'+ad,kayit,ad)
            self.assertEqual(self.oku('wiki/concepts/w-'+ad).on_bilgi['aktarim'],'t1')

    def test_sync_uyarisi_rapora_duser(self):
        self.hazir()
        sahte={'conflicts':[],'status':'degraded','warnings':['not atlandi: x']}
        with mock.patch.object(aktar.istemci,'engine',return_value=sahte):
            r=self.uygula()
        m=(self.rapor/'aktarim-raporu-t1.md').read_text(encoding='utf-8')
        self.assertIn('not atlandi: x',m);self.assertIn('degraded',m)
    def test_sync_basarili_sayilmazsa_geri_temiz_sayilmaz(self):
        self.hazir();self.uygula()
        with mock.patch.object(aktar.istemci,'engine',return_value={'conflicts':[],'status':'degraded','warnings':['w']}):
            with self.assertRaises(aktar.SyncHatasi):aktar.geri(self.hedef,'t1')

class Onay(Uyg):
    def _otuz_bes(self):
        for i in range(35):self.claude_not(PROJE,'n%02d.md'%i,'---\nname: N%02d\ntype: feedback\n---\ngovde %02d\n'%(i,i))
        return Sahte(notlar=lambda g:her_zaman('B'+g['id'],'özet '+g['id']))
    def test_sigmayan_satir_isaretlenirse_her_zaman_olur(self):
        r=self.kuru(self._otuz_bes())
        sigmadi=self.plan()['her_zaman_sigmadi'][0]
        self.isaretle(r,sigmadi)
        self.uygula()
        n=self.oku('notes/'+notlar.dosya_adi(self.plan()['ogeler'][sigmadi]['baslik']))
        self.assertEqual(n.yukle,'her-zaman');self.assertEqual(n.ozet,'özet '+sigmadi)
    def test_isaretli_30u_asarsa_durur(self):
        r=self.kuru(self._otuz_bes())
        pl=self.plan()
        self.isaretle(r,*(pl['her_zaman_onay']+pl['her_zaman_sigmadi'][:1]))
        with self.assertRaises(aktar.OnayFazlaHatasi):self.uygula()
        self.assertEqual(agac(self.vault()),{})
        self.assertFalse((self.hedef/'state/aktarim-t1.jsonl').exists())

class Rapor(Uyg):
    def test_rapor_atomik_degisir_ve_hata_eskiyi_korur(self):
        r=self.hazir()
        once=r.read_text(encoding='utf-8');ino=r.stat().st_ino
        with mock.patch.object(aktar.os,'replace',side_effect=OSError('disk')):
            with self.assertRaises(OSError):aktar._uyari_yaz(r,['- x'])
        self.assertEqual(r.read_text(encoding='utf-8'),once)
        self.assertEqual([p.name for p in r.parent.iterdir()],[r.name])
        aktar._uyari_yaz(r,['- x'])
        self.assertIn('- x',r.read_text(encoding='utf-8'))
        self.assertNotEqual(r.stat().st_ino,ino)
        self.assertEqual(r.stat().st_mode&0o777,0o600)

class EmekliDurum(Uyg):
    def test_durum_eski_sayfa_dirilmez(self):
        self.yaz(self.kasa/'wiki/concepts/d.md','---\ntitle: D\ndurum: eski\n---\neski gövde\n')
        self.kaynak();r=self.kuru(self.modelle())
        self.assertTrue(any(x.startswith('- [ ] wiki/concepts/d.md · eski') for x in Path(r).read_text(encoding='utf-8').splitlines()))
        self.uygula()
        d=self.oku('wiki/concepts/d.md')
        self.assertEqual(d.durum,'arsiv');self.assertEqual(d.on_bilgi['onceki_status'],'eski')
        self.assertTrue(notlar.arsivde(d))
    def test_durum_eski_sayfa_onayli_etkin(self):
        self.yaz(self.kasa/'wiki/concepts/d.md','---\ntitle: D\ndurum: eski\n---\neski gövde\n')
        self.kaynak();r=self.kuru(self.modelle());self.isaretle(r,'wiki/concepts/d.md')
        self.uygula()
        d=self.oku('wiki/concepts/d.md')
        self.assertFalse(notlar.arsivde(d));self.assertEqual(d.on_bilgi['onceki_status'],'eski')

class Cikis(Uyg):
    def cli(self,*a):
        import io,contextlib
        o,e=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(o),contextlib.redirect_stderr(e):
            kod=aktar.main(list(a)+['--hedef',str(self.hedef),'--claude-kok',str(self.claude),'--kasa',str(self.kasa),'--rapor-dizini',str(self.rapor)])
        return kod,o.getvalue(),e.getvalue()
    def test_sync_uyarili_cikis_1_manifest_basilir(self):
        self.hazir()
        with mock.patch.object(aktar.istemci,'engine',return_value={'conflicts':[],'status':'degraded','warnings':['w']}):
            kod,o,e=self.cli('uygula','t1')
        self.assertEqual(kod,1)
        self.assertIn('aktarim-t1.jsonl',o);self.assertIn('UYARI',e);self.assertIn('geri',e)
        self.assertTrue((self.hedef/'state/aktarim-t1.jsonl').is_file())
    def test_sync_temizse_cikis_0(self):
        self.hazir()
        kod,o,e=self.cli('uygula','t1')
        self.assertEqual((kod,e),(0,''))
    def test_kota_cikis_2(self):
        self.kaynak()
        with mock.patch.object(aktar,'kuru',side_effect=aktar.am.KotaHatasi('kota')):
            kod,o,e=self.cli('kuru','t1')
        self.assertEqual(kod,2);self.assertIn('kota',e.lower());self.assertNotIn('Traceback',e)

class Cakisma(Uyg):
    def test_hedef_yollari_cakisirsa_yazmadan_durur(self):
        self.hazir()
        ortak=self.hedef/'vault/notes/ortak.md'
        with mock.patch.object(aktar,'_hedef_yol',return_value=ortak):
            with self.assertRaises(FileExistsError):self.uygula()
        self.assertEqual(agac(self.vault()),{})

class Motor(Uyg):
    def test_uygula_motor_sync(self):
        self.hazir(None,'%s/a.md'%PROJE)
        self.uygula()
        out=istemci.engine(self.hedef,['sync'],timeout=600)
        self.assertEqual(out['conflicts'],[])
        kayitlar={r['source'] for q in ('v gövde','y gövde','Gövde A','Gövde B') for r in istemci.engine(self.hedef,['context','--list','--limit','32','--',q])['records']}
        self.assertIn('arsiv/claude/%s/a.md'%PROJE,[x['kimlik'] for x in ara.ara(self.hedef,'Gövde A',self.root,arsiv=True)])
        self.assertIn('wiki/concepts/v.md',kayitlar);self.assertIn('wiki/concepts/y.md',kayitlar);self.assertIn('notes/Ayar A.md',kayitlar)

class Kilit(Uyg):
    def test_kilit_doluyken_durur(self):
        self.hazir()
        with (self.hedef/'write.lock').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(aktar.KilitHatasi):self.uygula()
        self.assertEqual(agac(self.vault()),{})
        with (self.hedef/'commit.lock').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(aktar.KilitHatasi):self.uygula()

class Geri(Uyg):
    def test_yarida_kalan_uygula_geri_alinir(self):
        self.hazir()
        gercek=aktar._yaz;sayac={'n':0}
        def yaz(*a,**k):
            sayac['n']+=1
            if sayac['n']==5:raise OSError('disk')
            return gercek(*a,**k)
        with mock.patch.object(aktar,'_yaz',yaz):
            with self.assertRaises(OSError):self.uygula()
        self.assertEqual(len(self.manifest()),5)
        self.assertEqual(aktar.geri(self.hedef,'t1'),[])
        self.assertEqual([p for p in self.vault().rglob('*') if p.is_file()],[])
        self.assertTrue((self.hedef/'state/aktarim-t1.geri-alindi.jsonl').is_file())
        self.assertFalse((self.hedef/'state/aktarim-t1.jsonl').exists())
        self.uygula()
    def test_geri_temiz(self):
        self.hazir()
        once=agac(self.hedef)
        self.uygula()
        self.assertEqual(aktar.geri(self.hedef,'t1'),[])
        self.assertEqual(agac(self.hedef),once)
        self.assertEqual(istemci.engine(self.hedef,['sync'],timeout=600)['conflicts'],[])
    def test_geri_degisen_dosyada_silmez(self):
        self.hazir();self.uygula()
        once=agac(self.hedef)
        n=self.vault()/'notes/Ayar B.md'
        n.write_text(n.read_text(encoding='utf-8')+'düzenleme\n',encoding='utf-8')
        sonra=agac(self.hedef)
        self.assertEqual(aktar.geri(self.hedef,'t1'),['vault/notes/Ayar B.md'])
        self.assertEqual(agac(self.hedef),sonra)
        self.assertTrue((self.hedef/'state/aktarim-t1.jsonl').is_file())
    def test_geri_sync_basarisizsa_temiz_sayilmaz(self):
        self.hazir();self.uygula()
        with mock.patch.object(aktar.istemci,'engine',side_effect=RuntimeError('Avenox')):
            with self.assertRaises(aktar.SyncHatasi):aktar.geri(self.hedef,'t1')
        self.assertEqual([p for p in self.vault().rglob('*') if p.is_file()],[])
        self.assertTrue((self.hedef/'state/aktarim-t1.jsonl').is_file())
        self.assertFalse((self.hedef/'state/aktarim-t1.geri-alindi.jsonl').exists())
        self.assertEqual(aktar.geri(self.hedef,'t1'),[])
        self.assertTrue((self.hedef/'state/aktarim-t1.geri-alindi.jsonl').is_file())
    def cli(self,*a):
        import io,contextlib
        o,e=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(o),contextlib.redirect_stderr(e):
            kod=aktar.main(list(a)+['--hedef',str(self.hedef)])
        return kod,o.getvalue(),e.getvalue()
    def test_cli_geri_cikis_kodlari(self):
        self.hazir();self.uygula()
        n=self.vault()/'notes/Ayar B.md'
        n.write_text(n.read_text(encoding='utf-8')+'x\n',encoding='utf-8')
        kod,out,_=self.cli('geri','t1');self.assertEqual(kod,2);self.assertIn('vault/notes/Ayar B.md',out)
        kod,_,err=self.cli('geri','yok');self.assertEqual(kod,1);self.assertTrue(err.strip())
    def test_geri_kilit_doluyken_durur(self):
        self.hazir();self.uygula()
        with (self.hedef/'write.lock').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(aktar.KilitHatasi):aktar.geri(self.hedef,'t1')

if __name__=='__main__':unittest.main()
