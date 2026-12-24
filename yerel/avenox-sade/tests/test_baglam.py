import json, os, shutil, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import baglam

SID = 'sinav-oturum-1'


class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / 'ev'
        (self.home / '.claude/projects/p').mkdir(parents=True)
        self.run_dir = self.tmp / 'run'
        self.run_dir.mkdir(mode=0o700)
        self.run_dir.chmod(0o700)
        self.anahtar = self.run_dir / 'anahtar'
        self.a = self.tmp / 'klasor-a'
        self.b = self.tmp / 'klasor-b'
        self.a.mkdir()
        self.b.mkdir()
        for p in (mock.patch.object(Path, 'home', return_value=self.home),
                  mock.patch.object(baglam, '_RUN', self.run_dir),
                  mock.patch.object(baglam, '_key', return_value=('claude', self.anahtar)),
                  mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': SID}),
                  mock.patch.object(Path, 'cwd', return_value=self.a)):
            p.start()
            self.addCleanup(p.stop)
        self.dokum = self.home / '.claude/projects/p' / (SID + '.jsonl')

    def yaz(self, satirlar):
        self.dokum.write_text(''.join(json.dumps(s) + '\n' for s in satirlar))

    def sahip(self, metin, sid=SID, cwd=None, **ek):
        return dict(type='user', sessionId=sid, cwd=str(cwd or self.a),
                    message=dict(role='user', content=metin), **ek)

    def bagla(self, stamp=None, kimlik=None, sid=SID):
        info = self.dokum.stat()
        baglam._exchange(self.anahtar, [time.monotonic() if stamp is None else stamp,
                                        str(self.a), sid, str(self.dokum),
                                        kimlik or [info.st_dev, info.st_ino]])

    def hata(self):
        with self.assertRaises(baglam.OturumHatasi) as c:
            baglam.get()
        return str(c.exception)


class Okuma(Taban):
    def test_baska_klasordeki_mesaj_gorunur(self):
        self.yaz([self.sahip('bir'), self.sahip('iki')])
        self.bagla()
        with mock.patch.object(Path, 'cwd', return_value=self.b):
            self.assertEqual(baglam.get(), (SID, ['bir', 'iki']))

    def test_klasor_degisince_yazilan_mesaj_gorunur(self):
        self.yaz([self.sahip('bir'), self.sahip('iki', cwd=self.b)])
        self.bagla()
        with mock.patch.object(Path, 'cwd', return_value=self.b):
            self.assertEqual(baglam.get(), (SID, ['bir', 'iki']))

    def kuyruk(self, metin, sid=SID, mod='prompt', kind='human'):
        return dict(type='attachment', isSidechain=False, sessionId=sid, cwd=str(self.a),
                    attachment=dict(type='queued_command', commandMode=mod,
                                    origin=dict(kind=kind), prompt=metin))

    def test_is_sirasinda_yazilan_mesaj_gorunur(self):
        self.yaz([self.sahip('bir'), self.kuyruk('iki')])
        self.bagla()
        self.assertEqual(baglam.get(), (SID, ['bir', 'iki']))

    def test_gorev_bildirimi_eki_sayilmaz(self):
        self.yaz([self.sahip('bir'), self.kuyruk('bildirim', mod='task-notification', kind='task-notification')])
        self.bagla()
        self.assertEqual(baglam.get(), (SID, ['bir']))

    def test_baska_oturumun_kuyruk_eki_sayilmaz(self):
        self.yaz([self.sahip('bir'), self.kuyruk('yabanci', sid='baska')])
        self.bagla()
        self.assertEqual(baglam.get(), (SID, ['bir']))

    def test_kayan_klasorde_get_calisir(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        with mock.patch.object(Path, 'cwd', return_value=self.b):
            self.assertEqual(baglam.get()[1], ['bir'])

    def test_bag_yok_mesaji(self):
        self.yaz([self.sahip('bir')])
        self.assertEqual(self.hata(), baglam.NEDEN['bag_yok'])

    def test_zaman_asimi_mesaji(self):
        self.yaz([self.sahip('bir')])
        self.bagla(stamp=time.monotonic() - 91)
        self.assertEqual(self.hata(), baglam.NEDEN['zaman'])

    def test_kapali_mesaji(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        baglam._stop(SID).touch()
        self.assertEqual(self.hata(), baglam.NEDEN['kapali'])

    def test_dokum_degisti_mesaji(self):
        self.yaz([self.sahip('bir')])
        self.bagla(kimlik=[0, 0])
        self.assertEqual(self.hata(), baglam.NEDEN['dokum'])

    def test_mesaj_yok_mesaji(self):
        self.yaz([dict(type='assistant', sessionId=SID, message=dict(role='assistant', content='x'))])
        self.bagla()
        self.assertEqual(self.hata(), baglam.NEDEN['mesaj_yok'])

    def test_baska_oturum_reddedilir(self):
        self.yaz([self.sahip('bir', sid='baska-oturum')])
        self.bagla()
        self.assertEqual(self.hata(), baglam.NEDEN['mesaj_yok'])
        self.bagla()
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'baska-oturum'}):
            self.assertEqual(self.hata(), 'Oturum doğrulanamadı.')

    def test_yan_zincir_satiri_sayilmaz(self):
        self.yaz([self.sahip('bir'), self.sahip('yan', isSidechain=True)])
        self.bagla()
        self.assertEqual(baglam.get()[1], ['bir'])

    def test_dokum_silindi_mesaji(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        self.dokum.unlink()
        self.assertEqual(self.hata(), baglam.NEDEN['dokum'])

    def test_bag_tek_kullanimlik(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        baglam.get()
        self.assertEqual(self.hata(), baglam.NEDEN['bag_yok'])


class Durdur(Taban):
    def test_kayan_klasorde_durdur_calisir(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        with mock.patch.object(Path, 'cwd', return_value=self.b):
            baglam.stop()
        self.assertTrue(baglam._stop(SID).exists())

    def test_durdur_dokum_silindi(self):
        self.yaz([self.sahip('bir')])
        self.bagla()
        self.dokum.unlink()
        with self.assertRaises(baglam.OturumHatasi) as c:
            baglam.stop()
        self.assertEqual(str(c.exception), baglam.NEDEN['dokum'])

    def test_durdur_bag_yok(self):
        with self.assertRaises(baglam.OturumHatasi) as c:
            baglam.stop()
        self.assertEqual(str(c.exception), baglam.NEDEN['bag_yok'])


if __name__ == '__main__':
    unittest.main()
