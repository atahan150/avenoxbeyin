import sys, os, json, shutil, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import istemci, notlar
from beyin_v3_sync import parse
from beyin_v3_notes import validate_source_name

class Taban(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.root,True)
        self.v=self.root/'vault'
        self.v.mkdir()
    def yaz(self,rel,metin):
        p=self.v/rel
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(metin,encoding='utf-8')
        return p

class Okuma(Taban):
    def test_kimlik_depo_goreli(self):
        a=self.yaz('arsiv/claude/a/MEMORY.md','x');b=self.yaz('arsiv/claude/b/MEMORY.md','y')
        ka,kb=notlar.oku(self.v,a).kimlik,notlar.oku(self.v,b).kimlik
        self.assertEqual((ka,kb),('arsiv/claude/a/MEMORY.md','arsiv/claude/b/MEMORY.md'))
    def test_varsayilanlar(self):
        n=notlar.oku(self.v,self.yaz('notes/a.md','merhaba'))
        self.assertEqual((n.kapsam,n.yukle,n.durum,n.proje,n.ozet,n.bitis),('genel','arandiginda','etkin',None,None,None))
    def test_bozuk_on_bilgi_cokmez(self):
        n=notlar.oku(self.v,self.yaz('notes/a.md','---\ndurum: arsiv\nmerhaba'))
        self.assertEqual((n.on_bilgi,n.govde),({},'---\ndurum: arsiv\nmerhaba'))
    def test_alanlar(self):
        n=notlar.oku(self.v,self.yaz('notes/a.md','---\nkapsam: proje\nproje: /a/b\nyukle: her-zaman\nozet: kisa\npreference_until: 2030-01-01T00:00:00+00:00\n---\ngovde\n'))
        self.assertEqual((n.kapsam,n.proje,n.yukle,n.ozet,n.bitis,n.govde),('proje','/a/b','her-zaman','kisa','2030-01-01T00:00:00+00:00','govde\n'))
    def test_tara_arsivi_ayirir(self):
        self.yaz('notes/a.md','a');self.yaz('wiki/b.md','---\ndurum: arsiv\n---\nb')
        e=list(notlar.tara(self.v));a=list(notlar.tara(self.v,arsiv=True))
        self.assertEqual((len(e),len(a)),(1,1))
        self.assertNotEqual(e[0].kimlik,a[0].kimlik)
    def test_nokta_klasor_atlanir(self):
        self.yaz('notes/.raw/x.md','x');self.yaz('notes/a.md','a')
        self.assertEqual([n.kimlik for n in notlar.tara(self.v)],['notes/a.md'])
    def test_symlink_reddedilir(self):
        d=self.yaz('dis/x.md','x');self.yaz('notes/a.md','a')
        (self.v/'notes/l.md').symlink_to(d)
        self.assertEqual([n.kimlik for n in notlar.tara(self.v)],['notes/a.md'])
        with self.assertRaises(ValueError):notlar.oku(self.v,self.v/'notes/l.md')
    def test_dis_yol_ve_sabit_baglanti(self):
        d=self.root/'dis.md';d.write_text('x')
        with self.assertRaises(ValueError):notlar.oku(self.v,d)
        a=self.yaz('notes/a.md','a');os.link(a,self.v/'notes/b.md')
        with self.assertRaises(ValueError):notlar.oku(self.v,a)
    def test_tara_emekli_status(self):
        self.yaz('notes/a.md','---\nstatus: deprecated\n---\nx')
        self.assertEqual(list(notlar.tara(self.v)),[])
        a=list(notlar.tara(self.v,arsiv=True))
        self.assertEqual(len(a),1);self.assertTrue(notlar.arsivde(a[0]))
    def test_baslik_onceligi(self):
        self.assertEqual(notlar.oku(self.v,self.yaz('notes/a.md','---\ntitle: Ön\n---\n# Gövde\n')).baslik,'Ön')
        self.assertEqual(notlar.oku(self.v,self.yaz('notes/b.md','x\n# Başlık\n')).baslik,'Başlık')
        self.assertEqual(notlar.oku(self.v,self.yaz('notes/c.md','düz')).baslik,'c')
    def test_seviye_sirasi(self):
        def n(**k):
            return notlar.Not('k',Path('k'),'b',k.get('kapsam','genel'),k.get('proje'),'arandiginda',None,'etkin',None,'',{})
        s=[Path('/a/b'),Path('/a')]
        self.assertEqual(notlar.seviye_sirasi(n(kapsam='proje',proje='/a'),s),1)
        self.assertIsNone(notlar.seviye_sirasi(n(kapsam='proje',proje='/c'),s))
        self.assertEqual(notlar.seviye_sirasi(n(),s),2)
        self.assertEqual(notlar.seviye_sirasi(n(kapsam='gun',proje='/a/b'),s),0)
        self.assertEqual(notlar.seviye_sirasi(n(kapsam='gun'),s),2)
    def test_bugun_gecerli(self):
        simdi=datetime(2030,1,1,tzinfo=timezone.utc)
        def n(kapsam,bitis):
            return notlar.Not('k',Path('k'),'b',kapsam,None,'arandiginda',None,'etkin',bitis,'',{})
        self.assertTrue(notlar.bugun_gecerli(n('gun',(simdi+timedelta(hours=1)).isoformat()),simdi))
        self.assertFalse(notlar.bugun_gecerli(n('gun',(simdi-timedelta(hours=1)).isoformat()),simdi))
        self.assertFalse(notlar.bugun_gecerli(n('genel',(simdi+timedelta(hours=1)).isoformat()),simdi))
        self.assertFalse(notlar.bugun_gecerli(n('gun',None),simdi))
        self.assertFalse(notlar.bugun_gecerli(n('gun','bozuk'),simdi))
    def test_arsivde_motorla_ayni(self):
        from beyin_v3 import _status_word
        for i,ob in enumerate(({'status':'ARŞİV'},{'status':'Arşiv'},{'durum':'eski'},{'status':'archived now'},{'status':'current'},{'status':'eski','durum':'etkin'},{})):
            m='---\n'+json.dumps(ob,ensure_ascii=False)+'\n---\nx'
            n=notlar.oku(self.v,self.yaz(f'notes/s{i}.md',m))
            self.assertEqual(notlar.arsivde(n),_status_word(ob) in notlar.RETIRED_STATUSES,ob)
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,self.yaz('notes/e.md','---\nstatus: ARŞİV\n---\nx'))))
        self.assertTrue(notlar.arsivde(notlar.oku(self.v,self.yaz('notes/f.md','---\ndurum: eski\n---\nx'))))
    def test_bos_baslik_govdeden_sonra_stem(self):
        self.assertEqual(notlar.oku(self.v,self.yaz('notes/h.md','# \n')).baslik,'h')
    def test_dosya_adi_cjk_ve_aygit(self):
        a=notlar.dosya_adi('漢'*100);self.assertLessEqual(len(a[:-3].encode()),200)
        validate_source_name('notes/'+a)
        b=notlar.dosya_adi('con'+'x'*0+'.'+'y'*150);validate_source_name('notes/'+b)
        self.assertEqual(notlar.dosya_adi('CON'),'CON not.md')
    def test_dosya_adi(self):
        self.assertEqual(notlar.dosya_adi('Oyun: bot/kural?'),'Oyun botkural.md')
        self.assertEqual(notlar.dosya_adi('çğıöşü İ'),'çğıöşü İ.md')
        self.assertEqual(notlar.dosya_adi('.gizli'),'gizli.md')
        self.assertEqual(notlar.dosya_adi('CON'),'CON not.md')
        self.assertEqual(notlar.dosya_adi('nul.txt'),'nul not.txt.md')
        self.assertEqual(notlar.dosya_adi('???'),'adsiz.md')
        self.assertEqual(notlar.dosya_adi('a  b\t\x00c. '),'a bc.md')
        self.assertEqual(len(notlar.dosya_adi('x'*300)),103)
        for b in ('Oyun: bot/kural?','çğıöşü İ','.gizli','CON','nul.txt','???','x'*300,'ab. .'):
            validate_source_name('notes/'+notlar.dosya_adi(b))

class Yazma(Taban):
    GOVDE='# Başlık\ngövde: satır\n\n  son  \n'
    def test_on_bilgi_yaz_yaml_korur(self):
        m='---\ntitle: Parfüm\ndurum: etkin\nonceki_status: x\ntags:\n  - a\n  - b\n# yorum\nkonu:   boşluklu\n---\n'+self.GOVDE
        y=notlar.on_bilgi_yaz(m,{'durum':'arsiv','onceki_status':None,'tags':None,'ozet':'A: b # c','kaynak':['x','y']})
        self.assertTrue(y.endswith('---\n'+self.GOVDE))
        self.assertIn('# yorum\nkonu:   boşluklu\n',y)
        self.assertNotIn('tags',y);self.assertNotIn('onceki',y)
        self.assertIn('\n  - "x"\n  - "y"\n',y)
        ob,g=parse(y)
        self.assertEqual(ob['durum'],'arsiv');self.assertEqual(ob['ozet'],'A: b # c')
        self.assertEqual(ob['kaynak'],['x','y']);self.assertEqual(ob['title'],'Parfüm');self.assertEqual(g,self.GOVDE)
        self.assertLess(y.index('title:'),y.index('durum:'))
    def test_on_bilgi_yaz_motorun_okuyamadigi_yamli_reddeder(self):
        for m in ('---\ntags:\n- a\n---\ngovde\n','---\nd: >\n  x\n---\ngovde\n','---\nm:\n  a:\n    b: 1\n---\ngovde\n'):
            with self.assertRaises(ValueError):notlar.on_bilgi_yaz(m,{'durum':'arsiv'})
    def test_on_bilgi_yaz_json_blok(self):
        self.assertEqual(istemci.engine(self.root,['init'])['initialized'],True)
        istemci.engine(self.root,['note-create','--file','-'],dict(source='notes/j.md',text='gövde\n',metadata=dict(title='Jx')))
        metin=(self.v/'notes/j.md').read_text(encoding='utf-8')
        self.assertTrue(metin.startswith('---\n{'))
        y=notlar.on_bilgi_yaz(metin,{'durum':'arsiv','kaynak':['x']})
        self.assertTrue(y.startswith('---\n{'))
        blok=y.split('\n---\n')[0][4:]
        ob=json.loads(blok);self.assertEqual((ob['durum'],ob['kaynak']),('arsiv',['x']))
        self.assertEqual(y.split('\n---\n',1)[1],metin.split('\n---\n',1)[1])
    def test_yaml_bos_liste(self):
        y=notlar.on_bilgi_yaz('---\ntitle: A\n---\nx',{'kaynak':[]})
        self.assertIn('kaynak: []\n',y);self.assertEqual(parse(y)[0]['kaynak'],[])
    def test_on_bilgi_yaz_yeni_blok(self):
        y=notlar.on_bilgi_yaz('merhaba\n',{'durum':'etkin','x':None})
        self.assertTrue(y.startswith('---\n{'));self.assertTrue(y.endswith('\n---\nmerhaba\n'))
        self.assertEqual(parse(y),({'durum':'etkin'},'merhaba\n'))
        self.assertEqual(notlar.on_bilgi_yaz('merhaba\n',{'x':None}),'merhaba\n')
    def test_on_bilgi_farki(self):
        m='---\ndurum: etkin\n---\ngövde\n'
        old,new=notlar.on_bilgi_farki(m,{'durum':'arsiv'})
        self.assertEqual(old,'---\ndurum: etkin\n---\n')
        self.assertEqual(m.replace(old,new,1),notlar.on_bilgi_yaz(m,{'durum':'arsiv'}))
        m='ilk satır\nikinci\n'
        old,new=notlar.on_bilgi_farki(m,{'durum':'arsiv'})
        self.assertEqual(old,'ilk satır\n')
        self.assertEqual(parse(m.replace(old,new,1)),({'durum':'arsiv'},'ilk satır\nikinci\n'))
        with self.assertRaises(ValueError):notlar.on_bilgi_farki('',{'a':'b'})
    def test_motor_gidis_donus(self):
        istemci.engine(self.root,['init'])
        istemci.engine(self.root,['note-create','--file','-'],dict(source='notes/js.md',text='kelebekmor jsonlu\n',metadata=dict(title='Jsonlu')))
        self.yaz('notes/ya.md','---\ntitle: Yamlli\ntags:\n  - a\n---\nkelebekmor yamlli\n')
        self.yaz('notes/dz.md','kelebekmor duz\n')
        for ad in ('js','ya','dz'):
            p=self.v/f'notes/{ad}.md'
            p.write_text(notlar.on_bilgi_yaz(p.read_text(encoding='utf-8'),{'durum':'etkin','ozet':'A: b # c','kaynak':['x','y'],'tags':None}),encoding='utf-8')
        s=istemci.engine(self.root,['sync'])
        self.assertEqual((s['status'],s['conflicts']),('succeeded',[]))
        r=istemci.engine(self.root,['context','--list','kelebekmor'])
        self.assertEqual(sorted(x['source'] for x in r['records']),['notes/dz.md','notes/js.md','notes/ya.md'])
        for n in notlar.tara(self.v):
            self.assertEqual((n.durum,n.ozet,n.on_bilgi['kaynak']),('etkin','A: b # c',['x','y']))
        # arşive alınan not motorda da emekli sayılır
        p=self.v/'notes/dz.md';p.write_text(notlar.on_bilgi_yaz(p.read_text(encoding='utf-8'),{'durum':'arsiv'}),encoding='utf-8')
        self.assertEqual(istemci.engine(self.root,['sync'])['conflicts'],[])
        r=istemci.engine(self.root,['context','--list','kelebekmor'])
        self.assertNotIn('notes/dz.md',[x['source'] for x in r['records']])

if __name__=='__main__':unittest.main()
