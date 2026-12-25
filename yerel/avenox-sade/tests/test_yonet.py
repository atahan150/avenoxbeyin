import sys, os, json, shutil, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import istemci, notlar, yonet
from extras.bekci import portal

CUMLE="create'te load alanını her oturumda işe yarayacak kural, tercih, düzeltme ve çalışma yöntemi için ya da kullanıcı açıkça her zaman hatırlanmasını istediyse her-zaman yap ve kısa ozet yaz; ayrıntı, geçmiş, durum ve kaynak bilgisi için arandiginda."

def ob(**k):
    return '---\n'+json.dumps(k,ensure_ascii=False)+'\n---\n'

class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.root.mkdir(mode=0o700)
        self.home=self.tmp/'home'
        self.cwd=self.home/'is'/'proje'
        self.cwd.mkdir(parents=True)
        for p in (mock.patch.object(Path,'home',return_value=self.home),mock.patch.object(Path,'cwd',return_value=self.cwd)):
            p.start();self.addCleanup(p.stop)
        istemci.engine(self.root,['init'])
        self.v=self.root/'vault'
    def yaz(self,yol,metin):
        p=self.v/yol
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(metin,encoding='utf-8')
    def okuma(self,yol):
        return (self.v/yol).read_text(encoding='utf-8')
    def esitle(self):
        r=istemci.engine(self.root,['sync'])
        self.assertEqual(r['conflicts'],[])
        self.assertEqual(r['status'],'succeeded')
    def dizinde(self,kimlik,sorgu):
        r=istemci.engine(self.root,['context','--list','--limit','32','--',sorgu])
        return kimlik in [x['source'] for x in r['records']]
    def review(self):
        r=yonet.Review(self.root,('bir kullanıcı mesajı',))
        r.call('history',dict(query='',page='1'))
        return r
    def karar(self,r,ad,a):
        self.assertEqual(r.call(ad,a)['status'],'staged')
        return r.commit()
    def kimlik_ref(self,r,kimlik,arsiv=False):
        r.call('archived' if arsiv else 'search',dict(query='',page='1'))
        for k,(s,n) in r.refs.items():
            if n.kimlik==kimlik:return k
        raise AssertionError(kimlik)
    def oku_hepsi(self,r,ref):
        i=1
        while r.call('read',dict(id=ref,page=str(i)))['more']:i+=1
    def yarat(self,**k):
        a=dict(scope='project',text='Kısa karar metni',reason='r',load='arandiginda',ozet='-')
        a.update(k)
        a.setdefault('title',next(l for l in a['text'].splitlines() if l.strip()).strip().lstrip('#').strip())
        r=self.review();r.call('search',dict(query='',page='1'))
        return self.karar(r,'create',a)

class Olustur(Taban):
    def test_create_notes_yolu_ve_on_bilgi(self):
        self.yarat(text='Mavi tema tercih edilir\n\nayrıntı')
        n=notlar.oku(self.v,'notes/Mavi tema tercih edilir.md')
        self.assertEqual(n.kapsam,'proje')
        self.assertEqual(n.proje,str(self.cwd))
        self.assertEqual(n.yukle,'arandiginda')
        self.assertEqual(n.durum,'etkin')
        self.assertEqual(n.govde.count('ayrıntı'),1)
        self.assertIn('# Mavi tema tercih edilir\n\n',n.govde)
        self.esitle()
        satir=json.loads((self.root/'audit.jsonl').read_text().splitlines()[-1])
        self.assertEqual(satir['ref'],'notes/Mavi tema tercih edilir.md')
        self.assertTrue(self.dizinde('notes/Mavi tema tercih edilir.md','mavi'))
    def test_create_global_ve_her_zaman(self):
        self.yarat(scope='global',text='Genel kural',load='her-zaman',ozet='Kısa özet')
        n=notlar.oku(self.v,'notes/Genel kural.md')
        self.assertEqual((n.kapsam,n.proje,n.yukle,n.ozet),('genel',None,'her-zaman','Kısa özet'))
    def test_create_her_zaman_ozetsiz_reddedilir(self):
        r=self.review();r.call('search',dict(query='',page='1'))
        for load,ozet in (('her-zaman','-'),('her-zaman','   '),('her-zaman','a'*121),('arandiginda','gereksiz')):
            with self.assertRaises(ValueError):
                r.call('create',dict(scope='project',text='x',reason='r',load=load,ozet=ozet,title='Başlık'))
    def test_create_portal_yolu(self):
        a=dict(scope='project',text='x',reason='y',load='arandiginda',ozet='-',title='Başlık')
        self.assertEqual(portal.tool(dict(name='create',arguments=a))[0],'create')
    def test_create_baslik_cakismasi(self):
        self.yarat(text='Aynı başlık')
        self.yarat(text='Aynı başlık')
        self.assertTrue((self.v/'notes/Aynı başlık.md').exists())
        self.assertTrue((self.v/'notes/Aynı başlık (2).md').exists())
        self.esitle()
    def test_create_baslik_alanindan(self):
        uzun='Bu çok uzun tek bir cümledir '*6
        self.yarat(text=uzun,title='Tam başlık')
        n=notlar.oku(self.v,'notes/Tam başlık.md')
        self.assertEqual(n.baslik,'Tam başlık')
        self.assertIn('# Tam başlık\n\n'+uzun.strip(),n.govde)
    def test_gecersiz_baslik_oturumu_dusurmez(self):
        a=dict(scope='project',text='x',reason='y',load='arandiginda',ozet='-',title='')
        self.assertEqual(portal.tool(dict(name='create',arguments=a))[0],'create')
        r=self.review();r.call('search',dict(query='',page='1'))
        for t in ('','   ','a'*81,'iki\nsatır','###'):
            res=r.call('create',dict(a,title=t))
            self.assertEqual(res,dict(status='invalid_title',message=yonet.BASLIK_KURALI))
            self.assertIsNone(r.decision)
        self.assertEqual(r.call('create',dict(a,title='Doğru'))['status'],'staged')
        self.assertEqual(r.commit(),'project')
    def test_oneri_satiri_proje_ve_baslik(self):
        self.yarat(scope='suggestion',text='Öneri metni',title='Öneri başlığı')
        satir=json.loads((self.root/'pool.jsonl').read_text().splitlines()[-1])
        self.assertEqual(satir['proje'],str(self.cwd))
        self.assertEqual(satir['title'],'Öneri başlığı')
        self.assertEqual(satir['project'],yonet.project_key())
    def test_zaman_satiri(self):
        t=datetime(2026,12,24,1,5,tzinfo=timezone(timedelta(hours=3)))
        self.assertEqual(yonet.zaman_satiri(t),'Şimdiki yerel tarih ve saat: 2026-12-24 01:05 (+03:00, Perşembe)')
    def test_policy_bes_mesaj(self):
        self.assertIn("İlk olarak history aracında boş sorguyla tüm sayfaları oku. Sahibin bu oturumdaki son en çok 5 mesajını görürsün, öncesini görmezsin. Gerekçende tüm geçmişi okuduğunu söyleme; kararını yalnız gördüğüne dayandır. Gördüğün mesajlarda dayanak yoksa 'son 5 mesajda dayanak yok' de.",yonet.POLICY)
        self.assertTrue(yonet.POLICY.endswith(CUMLE))
        h=next(t for t in portal.TOOLS if t['name']=='history')
        self.assertIn('son en çok 5 mesaj',h['description'])
    def test_yerel_bolge(self):
        with mock.patch.object(os,'readlink',return_value='/usr/share/zoneinfo/Europe/Istanbul'):
            self.assertEqual(istemci.yerel_bolge(),'Europe/Istanbul')
            (self.home/'.claude').mkdir()
            (self.home/'.claude/settings.json').write_text('{}')
            (self.home/'.local/bin').mkdir(parents=True)
            (self.home/'.local/bin/claude').write_text('')
            self.assertEqual(istemci.command('x')[1]['TZ'],'Europe/Istanbul')
        with mock.patch.object(os,'readlink',side_effect=OSError):
            self.assertIsNone(istemci.yerel_bolge())
    def test_today_tercih(self):
        self.yarat(scope='today',text='Bugünlük tercih')
        n=notlar.oku(self.v,'notes/Bugünlük tercih.md')
        self.assertEqual(n.kapsam,'gun')
        self.assertEqual(n.on_bilgi['kind'],'preference')
        self.assertTrue(n.bitis)
        self.esitle()
    def test_policy_cumlesi(self):
        self.assertTrue(yonet.POLICY.endswith(CUMLE))

class Temizlik(Taban):
    def arsivle(self,kimlik):
        r=self.review();r.call('search',dict(query='',page='1'))
        ref=self.kimlik_ref(r,kimlik);self.oku_hepsi(r,ref)
        return self.karar(r,'archive',dict(ids=ref,reason='r'))
    def geri(self,kimlik):
        r=self.review();r.call('search',dict(query='',page='1'))
        ref=self.kimlik_ref(r,kimlik,True);self.oku_hepsi(r,ref)
        return self.karar(r,'restore',dict(ids=ref,reason='r'))
    def test_arsivle_on_bilgisiz_not(self):
        self.yaz('notes/elle.md','# Elle\n\ngövde metni\n')
        self.esitle()
        self.arsivle('notes/elle.md')
        m=self.okuma('notes/elle.md')
        self.assertEqual(m.count('gövde metni'),1)
        self.assertTrue(m.endswith('# Elle\n\ngövde metni\n'))
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,'notes/elle.md')))
        self.esitle()
    def gidis_donus(self,kimlik,status,sorgu):
        self.arsivle(kimlik)
        n=notlar.oku(self.v,kimlik)
        self.assertEqual((n.on_bilgi['durum'],n.on_bilgi['status'],n.on_bilgi['onceki_status']),('arsiv','arsiv',status))
        self.esitle()
        self.assertEqual(self.geri(kimlik),'restore')
        n=notlar.oku(self.v,kimlik)
        self.assertEqual((n.on_bilgi.get('status'),n.on_bilgi['durum']),(status,'etkin'))
        self.assertNotIn('onceki_status',n.on_bilgi)
        self.assertFalse(notlar.arsivde(n))
        self.esitle()
        self.assertTrue(self.dizinde(kimlik,sorgu))
    def test_archive_restore_json_on_bilgi(self):
        self.yaz('notes/j.md',ob(title='Jota',kapsam='genel',status='developing')+'# Jota\n\ngövdecik\n')
        self.esitle()
        self.gidis_donus('notes/j.md','developing','gövdecik')
    def test_archive_restore_yaml_on_bilgi(self):
        self.yaz('notes/y.md','---\ntitle: Yota\nkapsam: genel\nstatus: developing\n---\n# Yota\n\ngövdecik\n')
        self.esitle()
        self.gidis_donus('notes/y.md','developing','gövdecik')
    def test_archive_restore_motorla_yaratilan(self):
        self.yarat(text='Motor notu')
        self.arsivle('notes/Motor notu.md')
        self.esitle()
        self.assertEqual(self.geri('notes/Motor notu.md'),'restore')
        self.esitle()
        self.assertTrue(self.dizinde('notes/Motor notu.md','motor'))
    def test_restore_emekli_onceki_status(self):
        self.yaz('arsiv/claude/e/MEMORY.md',ob(title='Emekli',kapsam='genel',durum='arsiv',status='arsiv',onceki_status='superseded')+'# Emekli\n\nzürafa metni\n')
        self.esitle()
        self.geri('arsiv/claude/e/MEMORY.md')
        n=notlar.oku(self.v,'arsiv/claude/e/MEMORY.md')
        self.assertNotIn('status',n.on_bilgi)
        self.assertEqual(n.durum,'etkin')
        self.assertFalse(notlar.arsivde(n))
        self.esitle()
        rows=self.review().call('search',dict(query='zürafa',page='1'))['rows']
        self.assertEqual(len(rows),1)
    def test_restore_aktarimla_arsivlenen(self):
        for k in 'ab':
            self.yaz(f'arsiv/claude/{k}/MEMORY.md',ob(title='Eski '+k,kapsam='genel',durum='arsiv',status='arsiv')+f'# Eski {k}\n\nmetin {k}\n')
        self.esitle()
        self.assertEqual(self.geri('arsiv/claude/a/MEMORY.md'),'restore')
        self.assertFalse(notlar.arsivde(notlar.oku(self.v,'arsiv/claude/a/MEMORY.md')))
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,'arsiv/claude/b/MEMORY.md')))
    def test_merge_fazlalik_arsivlenir(self):
        self.yaz('notes/k.md',ob(title='Korunan',kapsam='genel')+'# Korunan\n\nA B\n')
        self.yaz('notes/f.md',ob(title='Fazla',kapsam='genel')+'# Fazla\n\nA\n')
        self.esitle()
        r=self.review()
        k=self.kimlik_ref(r,'notes/k.md');f=self.kimlik_ref(r,'notes/f.md')
        self.oku_hepsi(r,k);self.oku_hepsi(r,f)
        self.karar(r,'merge',dict(ids=f,keep=k,reason='r'))
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,'notes/f.md')))
        self.assertFalse(notlar.arsivde(notlar.oku(self.v,'notes/k.md')))
        self.esitle()

class Arama(Taban):
    def test_tuhaf_kapsam_global(self):
        self.yaz('notes/t.md',ob(title='Tuhaf',kapsam='garip',proje=str(self.home/'baska'))+'x\n')
        self.yaz('notes/u.md',ob(title='Projesiz',kapsam='proje')+'y\n')
        got=dict((n.kimlik,s) for s,n in yonet.notes(self.root))
        self.assertEqual(got,{'notes/t.md':'global','notes/u.md':'global'})

    def test_search_bos_sorgu(self):
        self.yaz('notes/a.md',ob(title='A',kapsam='proje',proje=str(self.cwd))+'alfa\n')
        self.yaz('notes/b.md',ob(title='B',kapsam='genel')+'beta\n')
        self.yaz('notes/c.md',ob(title='C',kapsam='proje',proje=str(self.home/'baska'))+'gama\n')
        r=self.review()
        with mock.patch.object(yonet.ara,'ara',side_effect=AssertionError) as m:
            for q in ('','*'):
                rows=r.call('search',dict(query=q,page='1'))['rows']
                self.assertEqual(sorted(x['scope'] for x in rows),['global','project'])
        m.assert_not_called()
    def test_search_motorla(self):
        self.yaz('notes/a.md',ob(title='Parfüm',kapsam='proje',proje=str(self.cwd))+'Parfümler hakkında kural\n')
        self.yaz('notes/c.md',ob(title='Diğer',kapsam='proje',proje=str(self.home/'baska'))+'Parfümler hakkında başka kural\n')
        self.esitle()
        rows=self.review().call('search',dict(query='parfümün',page='1'))['rows']
        self.assertEqual([x['scope'] for x in rows],['project'])
        self.assertTrue(rows[0]['match'])

class Oturum(Taban):
    def ayar(self,run,model='claude-opus-5-5'):
        r=self.review()
        cmd=(['/usr/bin/bwrap','--remount-ro','/','--','/cli'],{},'sid1')
        gorulen=[]
        def sahte(c,**k):
            gorulen.append(c)
            return run(r,c,model)
        return r,cmd,sahte,gorulen
    def cagir(self,r,cmd,sahte,manager):
        with mock.patch.object(yonet,'command',return_value=cmd),mock.patch.object(yonet.subprocess,'run',side_effect=sahte):
            return yonet.oturum(self.root,r,'sistem',{'a':1},manager=manager,tools=portal.TOOLS,arac=portal.tool)
    def tamam(self,r,c,model):
        r.decision=('keep',{})
        adlar=['mcp__bekci__'+t['name'] for t in portal.TOOLS]
        out=json.dumps(dict(type='system',subtype='init',tools=adlar,session_id='sid1',model=model))+'\n'
        out+=json.dumps(dict(type='result',session_id='sid1',modelUsage={'claude-opus-5-5':{}},is_error=False))+'\n'
        return mock.Mock(returncode=0,stdout=out,stderr='')
    def test_oturum_kota(self):
        r,cmd,sahte,_=self.ayar(lambda r,c,m:mock.Mock(returncode=1,stdout='',stderr='429 rate limit'))
        self.assertEqual(self.cagir(r,cmd,sahte,Path('/x/m.py')),'quota')
    def test_oturum_tamam(self):
        r,cmd,sahte,gorulen=self.ayar(self.tamam)
        yol=Path('/x/ozel-yonetici.py')
        self.assertEqual(self.cagir(r,cmd,sahte,yol),'ok')
        c=gorulen[0]
        i=c.index('/manager.py')
        self.assertEqual((c[i-2],c[i-1]),('--ro-bind',yol))
        degerler=c[c.index('--allowedTools')+1]
        self.assertEqual(degerler,','.join(sorted('mcp__bekci__'+t['name'] for t in portal.TOOLS)))
    def test_oturum_yanlis_model_reddedilir(self):
        r,cmd,sahte,_=self.ayar(self.tamam,model='baska')
        with self.assertRaises(ValueError):
            self.cagir(r,cmd,sahte,Path('/x/m.py'))
    def test_notes_acik_cwd(self):
        self.yaz('notes/p.md',ob(title='P',kapsam='proje',proje=str(self.cwd))+'alfa\n')
        baska=self.home/'baska';baska.mkdir()
        self.assertEqual([(s,n.kimlik) for s,n in yonet.notes(self.root,cwd=self.cwd)],[('project','notes/p.md')])
        self.assertEqual(list(yonet.notes(self.root,cwd=baska)),[])
        self.assertEqual([(s,n.kimlik) for s,n in yonet.notes(self.root)],[('project','notes/p.md')])
        self.assertEqual(yonet.project_root(baska),baska)
    def test_review_cwd_ve_yalniz_genel(self):
        self.yaz('notes/a.md',ob(title='A',kapsam='proje',proje=str(self.cwd))+'alfa\n')
        self.yaz('notes/b.md',ob(title='B',kapsam='genel')+'beta\n')
        r=self.review()
        r.yalniz_genel=True
        rows=r.call('search',dict(query='',page='1'))['rows']
        self.assertEqual([x['scope'] for x in rows],['global'])
        r2=self.review();r2.cwd=self.home
        rows=r2.call('search',dict(query='',page='1'))['rows']
        self.assertEqual([x['scope'] for x in rows],['global'])
    def test_tercih_denetle(self):
        import beyin_v3_preferences
        temiz=dict(secret_filter=True,auto_sync=False,context_mode='off')
        with mock.patch.object(beyin_v3_preferences,'read',return_value=temiz):
            self.assertIsNone(yonet.tercih_denetle(self.root))
        kotu=dict(secret_filter=True,auto_sync=True,context_mode='off')
        with mock.patch.object(beyin_v3_preferences,'read',return_value=kotu):
            with self.assertRaises(ValueError):yonet.tercih_denetle(self.root)
            with mock.patch.object(yonet,'tercih_denetle',side_effect=ValueError) as m:
                with self.assertRaises(ValueError):yonet.manage(self.root,('x',),{})
                m.assert_called_once_with(self.root)
    def test_flip_modul_islevi(self):
        self.yaz('notes/f.md',ob(title='F',kapsam='genel')+'# F\n\nmetin\n')
        self.esitle()
        import hashlib
        sha=lambda:hashlib.sha256((self.v/'notes/f.md').read_bytes()).hexdigest()
        yonet.flip(self.root,'archive',{'notes/f.md':sha()})
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,'notes/f.md')))
        yonet.flip(self.root,'restore',{'notes/f.md':sha()})
        self.assertFalse(notlar.arsivde(notlar.oku(self.v,'notes/f.md')))

class Gerekce(unittest.TestCase):
    def test_gerekce_karardan_alinir(self):
        r=mock.Mock(decision=('reject',dict(reason='  Dayanak yok.  ')))
        self.assertEqual(yonet._gerekce(r),'Dayanak yok.')
    def test_ayrinti_doldurulur(self):
        r=mock.Mock(decision=('reject',dict(reason=' x ')));r.commit.return_value='reject'
        a={}
        self.assertEqual(yonet._bitir(r,a),'reject')
        self.assertEqual(a,dict(gerekce='x'))
        self.assertEqual(yonet._bitir(r,None),'reject')
    def test_politika_gerekce_cumlesi(self):
        self.assertIn('Gerekçen öneriyi yapan ajana gösterilir; kısa, açık ve ajanın anlayacağı biçimde yaz.',yonet.POLICY)

if __name__=='__main__':unittest.main()
