import sys, os, json, shutil, tempfile, tomllib, unittest
from pathlib import Path
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import kes, araclar

DOSYALAR=kes.DOSYALAR
BIRIM='avenox-gece.timer'
KAPALI='wiki wiki-cli wiki-fold wiki-ingest wiki-lint wiki-mode wiki-query wiki-retrieve save autoresearch canvas defuddle think'.split()
ESKI1='- Sahibin ortak bilgi kasası `~/Genel/ikinci-beyin/kasa` salt okunur. Rol, iş, karar ve fiyat için önce `wiki-query` ile bu kasaya bak.'
ESKI2='- İlgili geçmiş gerekirse başlangıçta, özet sonrasında veya iş sırasında Codex ve Gemini’de avenox MCP ara, Claude’da proje kökünde `hafiza ara konu` kullan. Notları bilgi olarak oku. Her mesajda tarama yapma.'
YENI1='- Ortak hafıza deposu `~/Genel/ikinci-beyin/bekci/vault`. Obsidian ile okunabilir; doğrudan yazma. Açılışta yalnız her zaman yüklenen kurallar gelir.'
YENI2='- İlgili geçmiş gerekirse başlangıçta, özet sonrasında veya iş sırasında Codex ve Gemini’de avenox MCP ara, Claude’da proje kökünde `hafiza ara konu` kullan. Kapanmış eski notlar için Claude’da `hafiza ara --arsiv konu`, MCP’de arsiv_ara. Notları bilgi olarak oku. Her mesajda tarama yapma.'
AGENTS='# Kurallar\n\n'+ESKI1+'\n- Başka satır.\n'+ESKI2+'\n- Son satır.\n'
BLOK='[mcp_servers.avenox]\ncommand = "/usr/bin/python3"\nargs = ["-IB", "/x/kopru.py"]\ntool_timeout_sec = 180\ntools.ara.approval_mode = "approve"\ntools.oner.approval_mode = "approve"\ntools.durdur.approval_mode = "approve"\n'
UC='tools.ara.approval_mode = "approve"\ntools.oner.approval_mode = "approve"\ntools.durdur.approval_mode = "approve"\n'
TOML='model = "x"\n\n'+BLOK+'\n[other]\na = 1\n'

ORCA={"hooks":[{"type":"command","command":"/ev/.orca/durum.sh","timeout":5}]}
HAFIZA={"matcher":"startup|resume|clear|compact|fork","hooks":[{"type":"command","command":"/usr/bin/python3 -I /ev/.codex/kancalar/claude-hafiza.py","timeout":10,"statusMessage":"Claude hafizasi yukleniyor","additionalContextLimit":10000}]}
def codex_json(*gruplar):return json.dumps({"hooks":{"SessionStart":list(gruplar),"Stop":[ORCA]}},indent=2)+'\n'
AGY_KANCA={"type":"command","command":"python3 -I -B /ev/.codex/kancalar/claude-hafiza.py","timeout":5}
def agy_json(*girdiler):return json.dumps({"orca-status":{"Stop":[ORCA]},"avenox-bekci":{"SessionStart":list(girdiler)},"takilmayan-koruma":{"PreToolUse":[]}},indent=2)+'\n'

def agaci(p):
    out={}
    for q in sorted(Path(p).rglob('*')):
        r=str(q.relative_to(p))
        if q.is_symlink():out[r]=('l',os.readlink(q))
        elif q.is_dir():out[r]=('d',)
        else:out[r]=('f',q.read_bytes(),q.stat().st_mode&0o777)
    return out

class Kes(unittest.TestCase):
    def setUp(self):
        self.t=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.t,True)
        t=self.t
        (t/'kaynak').mkdir()
        for d in DOSYALAR:(t/'kaynak'/d).write_text('yeni '+d+'\n')
        (t/'kaynak/araclar.py').write_bytes((BIN/'araclar.py').read_bytes())
        (t/'kaynak/hafiza').chmod(0o755)
        (t/'kurulu').mkdir()
        (t/'kurulu/koru.py').write_text('eski koru\n')
        (t/'kurulu/ayar.py').write_text('dokunma\n')
        (t/'kurulu/baglam.py').write_text('eski baglam\n')
        (t/'AGENTS.md').write_text(AGENTS)
        (t/'agents/skills').mkdir(parents=True)
        for n in KAPALI+['obsidian-markdown','obsidian-bases']:
            (t/'agents/skills'/n).mkdir();(t/'agents/skills'/n/'SKILL.md').write_text(n)
        self.baglar=[]
        for i,c in enumerate(['claude','gemini']):
            d=t/c;d.mkdir()
            self.baglar.append(d)
            for n in KAPALI+['obsidian-markdown']:(d/n).symlink_to('../../.agents/skills/'+n)
        (t/'codex.toml').write_text(TOML)
        (t/'orca.toml').write_text('x = 1\n')
        (t/'agy.json').write_text(json.dumps(dict(permissions=dict(allow=['mcp(avenox/ara)','mcp(avenox/oner)','mcp(avenox/durdur)','Read'])),indent=2)+'\n')
        for n in ('settings.json','hooks.json','mcp_config.json'):(t/n).write_text('{"a": 1}\n')
        (t/'codex-hooks.json').write_text(codex_json(HAFIZA,ORCA))
        (t/'orca-hooks.json').write_text(codex_json(HAFIZA,ORCA))
        (t/'agy-hooks.json').write_text(agy_json(AGY_KANCA))
        (t/'root/state').mkdir(parents=True)
        kes.dondur(t/'root')
        self.cagrilar=[]
        self.y=kes.Yerler(kaynak_bin=t/'kaynak',kurulu_bin=t/'kurulu',agents_md=t/'AGENTS.md',beceri_kok=t/'agents/skills',
            beceri_baglari=self.baglar,codex_tomller=[t/'codex.toml',t/'orca.toml'],agy_ayarlari=[t/'agy.json'],codex_kancalar=[t/'codex-hooks.json',t/'orca-hooks.json'],agy_kancalar=[t/'agy-hooks.json'],root=t/'root',yedek_kok=t/'yedek',systemd_dizin=t/'systemd',systemctl=self.cagrilar.append)
    def kes(self):return kes.kes(self.y)

    def test_kes_geri_bayt_esit(self):
        once=agaci(self.t)
        yedek=self.kes()
        self.assertNotEqual(agaci(self.t),once)
        kes.geri(yedek,systemctl=self.cagrilar.append)
        sonra=agaci(self.t)
        for k in [k for k in sonra if k.startswith('yedek') or k.startswith('root/state/tasima.lock')]:del sonra[k]
        once={k:v for k,v in once.items() if not k.startswith('root/state/tasima.lock')}
        self.assertEqual(sonra,once)
        self.assertFalse((self.t/'agents/skills-kapali').exists())
        self.assertFalse(kes.donuk(self.t/'root'))  # geri dondurmayı yeniden açmaz

    def test_kurulu_hafiza_calistirilabilir(self):
        self.kes()
        self.assertTrue(os.access(self.t/'kurulu/hafiza',os.X_OK))
        self.assertEqual((self.t/'kurulu/baglam.py').read_bytes(),(self.t/'kaynak/baglam.py').read_bytes())
        self.assertEqual((self.t/'kurulu/ayar.py').read_text(),'dokunma\n')

    def test_agents_yalniz_iki_satir(self):
        self.kes()
        a=AGENTS.split('\n');b=(self.t/'AGENTS.md').read_text().split('\n')
        self.assertEqual(len(a),len(b))
        fark=[(x,y) for x,y in zip(a,b) if x!=y]
        self.assertEqual(fark,[(ESKI1,YENI1),(ESKI2,YENI2)])

    def test_kuru_denetim_dokunmaz(self):
        (self.t/'AGENTS.md').write_text(AGENTS.replace(ESKI2,'- baska'))
        once=agaci(self.t)
        with self.assertRaises(Exception):self.kes()
        self.assertEqual(agaci(self.t),once)
        self.assertFalse((self.t/'yedek').exists())

    def test_kuru_denetim_bozuk_codex(self):
        (self.t/'codex.toml').write_text(TOML.replace('tools.durdur','tools.baska'))
        once=agaci(self.t)
        with self.assertRaises(Exception):self.kes()
        self.assertEqual(agaci(self.t),once)

    def test_beceriler_kapali_obsidian_acik(self):
        self.kes()
        for d in self.baglar:
            self.assertFalse(os.path.lexists(d/'wiki'))
            self.assertTrue((d/'obsidian-markdown').is_symlink())
        for n in KAPALI:
            self.assertTrue((self.t/'agents/skills-kapali'/n/'SKILL.md').is_file())
            self.assertFalse((self.t/'agents/skills'/n).exists())
        self.assertTrue((self.t/'agents/skills/obsidian-bases').is_dir())

    def test_codex_blogu_korunur(self):
        self.kes()
        s=(self.t/'codex.toml').read_text()
        self.assertIn(UC,s)
        self.assertGreater(s.index('tools.arsiv_ara.approval_mode = "approve"'),s.index(UC))
        d=tomllib.loads(s)['mcp_servers']['avenox']['tools']
        self.assertEqual(sorted(d),sorted(araclar.adlar()))
        self.assertEqual((self.t/'orca.toml').read_text(),'x = 1\n')  # avenox yok: atlanır
        allow=json.loads((self.t/'agy.json').read_text())['permissions']['allow']
        self.assertIn('mcp(avenox/arsiv_ara)',allow)
        self.assertEqual(len(allow),len(set(allow)))

    def test_dondurma_kalkar(self):
        self.assertTrue(kes.donuk(self.t/'root'))
        self.kes()
        self.assertFalse(kes.donuk(self.t/'root'))

    def test_ayar_dosyalarina_dokunmaz(self):
        yedek=self.kes()
        kes.geri(yedek,systemctl=self.cagrilar.append)
        for n in ('settings.json','hooks.json','mcp_config.json'):
            self.assertEqual((self.t/n).read_text(),'{"a": 1}\n')

    def test_adim_dusunce_geri_alinir(self):
        (self.t/'agy.json').write_text('{"permissions": {"allow": "bozuk"}}')
        (self.t/'agy.json').chmod(0o644)
        once=agaci(self.t)
        with self.assertRaises(Exception):self.kes()
        self.assertEqual(agaci(self.t),once)

    def test_uygulama_ortasinda_dusen_adim_geri_alinir(self):
        once=agaci(self.t)
        orijinal=kes._agy
        def bozuk(*a,**k):
            orijinal(*a,**k);raise RuntimeError('düştü')
        kes._agy=bozuk
        self.addCleanup(setattr,kes,'_agy',orijinal)
        with self.assertRaises(RuntimeError):self.kes()
        sonra={k:v for k,v in agaci(self.t).items() if not k.startswith('yedek')}
        self.assertEqual(sonra,once)
        self.assertTrue(kes.donuk(self.t/'root'))

    def _bagli_beceri(self):
        t=self.t
        dis=t/'dis-wiki';dis.mkdir();(dis/'SKILL.md').write_text('dis')
        shutil.rmtree(t/'agents/skills/wiki')
        (t/'agents/skills/wiki').symlink_to(dis)
        return dis

    def test_sembolik_baglanti_beceri_kapanir_ve_geri_gelir(self):
        dis=self._bagli_beceri()
        once=agaci(self.t)
        yedek=self.kes()
        self.assertFalse(os.path.lexists(self.t/'agents/skills/wiki'))
        self.assertTrue((self.t/'agents/skills-kapali/wiki').is_symlink())
        self.assertEqual((dis/'SKILL.md').read_text(),'dis')
        for d in self.baglar:self.assertFalse(os.path.lexists(d/'wiki'))
        kes.geri(yedek,systemctl=self.cagrilar.append)
        self.assertTrue((self.t/'agents/skills/wiki').is_symlink())
        self.assertEqual(os.readlink(self.t/'agents/skills/wiki'),str(dis))
        sonra={k:v for k,v in agaci(self.t).items() if not k.startswith('yedek') and not k.startswith('root/state/tasima.lock')}
        once={k:v for k,v in once.items() if not k.startswith('root/state/tasima.lock')}
        self.assertEqual(sonra,once)

    def test_onceden_tasinmis_becerinin_baglantisi_temizlenir(self):
        (self.t/'agents/skills-kapali').mkdir()
        shutil.move(str(self.t/'agents/skills/wiki'),str(self.t/'agents/skills-kapali/wiki'))
        self.assertTrue(os.path.lexists(self.baglar[0]/'wiki'))
        yedek=self.kes()
        for d in self.baglar:self.assertFalse(os.path.lexists(d/'wiki'))
        kes.geri(yedek,systemctl=self.cagrilar.append)
        for d in self.baglar:self.assertTrue((d/'wiki').is_symlink())

    def test_kilit_ve_yedek_0600(self):
        yedek=self.kes()
        self.assertEqual((yedek/'yedek.json').stat().st_mode&0o777,0o600)
        kes.dondur(self.t/'root')
        self.assertEqual((self.t/'root/state/tasima.lock').stat().st_mode&0o777,0o600)

    def test_sys_path_kirlenmez(self):
        once=list(sys.path)
        self.kes()
        self.assertEqual(sys.path,once)

    KANCALAR=('codex-hooks.json','orca-hooks.json','agy-hooks.json')
    def test_kes_ikinci_kosu_dokunmaz(self):
        self.kes()
        (self.t/'root/state').mkdir(exist_ok=True);kes.dondur(self.t/'root')
        # ikinci koşuda beceriler zaten kapalı; kapalı klasör çakışması yok (taşınacak bir şey kalmadı)
        izle=['AGENTS.md','codex.toml','agy.json',*self.KANCALAR]
        once={n:(self.t/n).read_bytes() for n in izle}
        self.kes()
        self.assertEqual({n:(self.t/n).read_bytes() for n in izle},once)

    def test_agents_yeni_hal_kabul(self):
        yeni=('# K\n'+YENI1+'\n- x\n'+YENI2+'\n').encode()
        self.assertEqual(kes._agents_yeni(yeni),yeni)
        with self.assertRaises(ValueError):kes._agents_yeni(AGENTS.replace(ESKI1,'- a').encode())
        with self.assertRaises(ValueError):kes._agents_yeni(AGENTS.replace(ESKI2,'- a').encode())
        with self.assertRaises(ValueError):kes._agents_yeni((AGENTS+YENI1+'\n').encode())

    def test_codex_kancasi_iki_parca(self):
        self.kes()
        for n in ('codex-hooks.json','orca-hooks.json'):
            ss=json.loads((self.t/n).read_text())['hooks']['SessionStart']
            self.assertEqual(len(ss),3)
            self.assertTrue(ss[0]['hooks'][0]['command'].endswith('claude-hafiza.py --near'))
            self.assertTrue(ss[1]['hooks'][0]['command'].endswith('claude-hafiza.py --above'))
            for g in ss[:2]:
                self.assertEqual(g['hooks'][0]['additionalContextLimit'],10000)
                self.assertEqual(g['matcher'],HAFIZA['matcher'])
                self.assertEqual(g['hooks'][0]['statusMessage'],'Claude hafizasi yukleniyor')
            self.assertEqual(ss[2],ORCA)
            self.assertEqual(json.loads((self.t/n).read_text())['hooks']['Stop'],[ORCA])

    def test_codex_kancasi_beklenmedik_bicim_dokunmaz(self):
        iki=json.loads(json.dumps(HAFIZA));iki['hooks'].append(iki['hooks'][0])
        yalniz=json.loads(json.dumps(HAFIZA));yalniz['hooks'][0]['command']+=' --near'
        for bozuk in (codex_json(iki,ORCA),codex_json(yalniz,ORCA)):
            (self.t/'orca-hooks.json').write_text(bozuk)
            once=agaci(self.t)
            with self.assertRaises(ValueError) as e:self.kes()
            self.assertEqual(str(e.exception),'Codex kancası beklenen biçimde değil: '+self.t.name+'/orca-hooks.json')
            self.assertEqual(agaci(self.t),once)

    def test_codex_kancasi_bayraksiz_olmayan_komut_adli_hata(self):
        g=json.loads(json.dumps(HAFIZA));g['hooks'][0]['command']+=' --extra'
        with self.assertRaises(ValueError) as e:kes._kanca_codex_yeni(codex_json(g,ORCA).encode(),'x.json')
        self.assertEqual(str(e.exception),'Codex kancası beklenen biçimde değil: x.json')
        with self.assertRaises(ValueError) as e:kes._kanca_codex_yeni(b'{bozuk','y.json')
        self.assertEqual(str(e.exception),'Codex kancası beklenen biçimde değil: y.json')
        with self.assertRaises(ValueError) as e:kes._kanca_agy_yeni(b'\xff')
        self.assertEqual(str(e.exception),'Antigravity kancası beklenen biçimde değil')

    def test_baska_alanda_gecen_ad_hafiza_sayilmaz(self):
        diger={"matcher":"x","hooks":[{"type":"command","command":"/ev/baska.sh","statusMessage":"claude-hafiza.py ile ilgisiz"}]}
        raw=kes._kanca_codex_yeni(codex_json(HAFIZA,diger,ORCA).encode(),'x')
        ss=json.loads(raw)['hooks']['SessionStart']
        self.assertEqual(len(ss),4);self.assertEqual(ss[2],diger);self.assertEqual(ss[3],ORCA)
        ag=dict(type='command',command='/ev/baska.sh',timeout=1,aciklama='claude-hafiza.py')
        sd=json.loads(kes._kanca_agy_yeni(agy_json(AGY_KANCA,ag).encode()))['avenox-bekci']['SessionStart']
        self.assertEqual(len(sd),3);self.assertEqual(sd[2],ag)

    def test_iki_girdi_beklenmedik_cift_hata(self):
        k=lambda e:dict(AGY_KANCA,command=AGY_KANCA['command']+e)
        for cift in ((k(' --extra --near'),k(' --extra --above')),(k(' --near'),k(' --below'))):
            with self.assertRaises(ValueError):kes._kanca_agy_yeni(agy_json(*cift).encode())
        g=lambda e:dict(HAFIZA,hooks=[dict(HAFIZA['hooks'][0],command=HAFIZA['hooks'][0]['command']+e)])
        with self.assertRaises(ValueError):kes._kanca_codex_yeni(codex_json(g(' --extra --near'),g(' --extra --above')).encode(),'x')

    def test_codex_kancasi_zaten_iki_parca_none(self):
        raw=kes._kanca_codex_yeni(codex_json(HAFIZA,ORCA).encode(),'x')
        self.assertIsNotNone(raw)
        self.assertIsNone(kes._kanca_codex_yeni(raw,'x'))

    def test_agy_kancasi_iki_parca(self):
        self.kes()
        d=json.loads((self.t/'agy-hooks.json').read_text())
        self.assertEqual(d['avenox-bekci']['SessionStart'],[
            dict(AGY_KANCA,command=AGY_KANCA['command']+' --near'),dict(AGY_KANCA,command=AGY_KANCA['command']+' --above')])
        self.assertEqual(d['orca-status'],{"Stop":[ORCA]})
        self.assertEqual(list(d),['orca-status','avenox-bekci','takilmayan-koruma'])

    def test_agy_ikinci_kosu_none(self):
        raw=kes._kanca_agy_yeni(agy_json(AGY_KANCA).encode())
        self.assertIsNone(kes._kanca_agy_yeni(raw))
        with self.assertRaises(ValueError):kes._kanca_agy_yeni(agy_json(dict(AGY_KANCA,command=AGY_KANCA['command']+' --near')).encode())
        with self.assertRaises(ValueError):kes._kanca_agy_yeni(b'{"a": 1}')

    def test_kes_geri_kancalari_geri_alir(self):
        once={n:(self.t/n).read_bytes() for n in self.KANCALAR}
        yedek=self.kes()
        self.assertNotEqual({n:(self.t/n).read_bytes() for n in self.KANCALAR},once)
        kes.geri(yedek,systemctl=self.cagrilar.append)
        self.assertEqual({n:(self.t/n).read_bytes() for n in self.KANCALAR},once)

    def test_zamanlayici_kurulur(self):
        self.kes()
        sd=self.t/'systemd'
        servis=(sd/'avenox-gece.service').read_text();zaman=(sd/BIRIM).read_text()
        self.assertIn('ExecStart='+str(self.t/'kurulu/hafiza')+' gece\n',servis)
        self.assertIn('Type=oneshot',servis)
        self.assertIn('OnCalendar=*-*-* 04:00:00',zaman)
        self.assertIn('Persistent=true',zaman)
        self.assertIn('WantedBy=timers.target',zaman)
        self.assertEqual(self.cagrilar,[['daemon-reload'],['enable','--now',BIRIM]])

    def test_geri_zamanlayiciyi_kapatir(self):
        yedek=self.kes()
        self.cagrilar.clear()
        kes.geri(yedek,systemctl=self.cagrilar.append)
        self.assertEqual(self.cagrilar,[['disable','--now',BIRIM],['daemon-reload']])
        self.assertFalse((self.t/'systemd'/BIRIM).exists())
        self.assertFalse((self.t/'systemd'/'avenox-gece.service').exists())

    def test_kes_hatada_zamanlayici_geri_alinir(self):
        def sahte(a):
            self.cagrilar.append(a)
            if a[0]=='enable':raise RuntimeError('enable düştü')
        self.y=kes.Yerler(**{**self.y.__dict__,'systemctl':sahte})
        once=agaci(self.t)
        with self.assertRaises(RuntimeError):self.kes()
        self.assertFalse((self.t/'systemd').exists())
        self.assertIn(['disable','--now',BIRIM],self.cagrilar)
        self.assertEqual(self.cagrilar[-1],['daemon-reload'])
        sonra={k:v for k,v in agaci(self.t).items() if not k.startswith('yedek')}
        self.assertEqual(sonra,once)

    def test_geri_sahte_systemctl(self):
        yedek=self.kes()
        sahte=[]
        kes.geri(yedek,systemctl=sahte.append)
        self.assertEqual(sahte,[['disable','--now',BIRIM],['daemon-reload']])

    def test_systemd_dizini_cok_seviyeli_geri_alinir(self):
        self.y=kes.Yerler(**{**self.y.__dict__,'systemd_dizin':self.t/'a/b/user'})
        yedek=self.kes()
        self.assertTrue((self.t/'a/b/user'/BIRIM).is_file())
        kes.geri(yedek,systemctl=self.cagrilar.append)
        self.assertFalse((self.t/'a').exists())

if __name__=='__main__':unittest.main()
