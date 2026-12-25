import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

KOK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KOK / 'bin'))
import koru

SEBEP = 'Bu komut yalnız sahibin. Sahip kendi kabuğunda ! ile çalıştırır.'


class KoruTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)

    def calistir(self, **alanlar):
        girdi = {'tool_name': 'Bash', 'tool_input': alanlar, 'cwd': str(self.home)}
        env = dict(os.environ, HOME=str(self.home))
        sonuc = subprocess.run([sys.executable, '-I', '-B', str(KOK / 'bin/koru.py'), 'claude'],
                               input=json.dumps(girdi), capture_output=True, text=True, env=env)
        self.assertEqual(sonuc.returncode, 0, sonuc.stderr)
        return json.loads(sonuc.stdout)['hookSpecificOutput'] if sonuc.stdout.strip() else None

    def reddedildi(self, **alanlar):
        cikti = self.calistir(**alanlar)
        return cikti is not None and cikti['permissionDecision'] == 'deny'

    def test_zincirli_oner_taninir(self):
        for metin in ('hafiza oner', "cd /tmp/x && hafiza oner <<'JSON'", 'true; hafiza durdur',
                      'false || hafiza oner', 'echo a\nhafiza oner',
                      'hafiza durdur; echo ok', 'echo x | hafiza oner; true', 'hafiza oner&&true', 'echo x | hafiza oner|cat'):
            with self.subTest(metin=metin):
                self.assertTrue(koru.HAFIZA.search(metin))
        for metin in ('hafiza ara x', 'echo hafiza onerisi'):
            with self.subTest(metin=metin):
                self.assertFalse(koru.HAFIZA.search(metin))

    def test_sahip_komutlari_reddedilir(self):
        for komut in ('hafiza tasi /a /b', 'bash -c "hafiza oneri-ret 1a2b3c4d x"',
                      'python3 /x/bin/hafiza oneri-kabul 1a2b3c4d genel',
                      'env A=1 ~/.local/bin/hafiza tasi /a /b',
                      '`hafiza tasi /a /b`', '"hafiza" tasi /a /b', "'hafiza' tasi /a /b",
                      '"/x/bin/hafiza" tasi /a /b', 'hafiza "tasi" /a /b',
                      "hafiza 'oneri-ret' 1a2b3c4d x", 'hafiza \\tasi /a /b',
                      '\\hafiza tasi /a /b', 'hafiza \\\ntasi /a /b',
                      'hafiza gece', 'hafiza gece-geri ab12cd34', 'hafiza panel', 'hafiza panel-kapat',
                      'bash -c "hafiza gece"'):
            with self.subTest(komut=komut):
                cikti = self.calistir(command=komut)
                self.assertEqual(cikti['permissionDecision'], 'deny')
                self.assertEqual(cikti['permissionDecisionReason'], SEBEP)

    def test_aktar_baglama_komutlari_reddedilir(self):
        for komut in ('python3 aktar.py bagla -home-u-p /home/u/p', 'python3 bin/aktar.py bagla -x /a --uygula',
                      'python3 ~/x/bin/aktar.py bagla-geri /y/yedek.tar.gz', 'cd /x && ./aktar.py bagla -x /a',
                      'bash -c "python3 aktar.py bagla -x /a"', '"aktar.py" bagla -x /a', 'aktar.py "bagla-geri" y',
                      'aktar.py \\\nbagla -x /a'):
            with self.subTest(komut=komut):
                cikti = self.calistir(command=komut)
                self.assertEqual(cikti['permissionDecision'], 'deny')
                self.assertEqual(cikti['permissionDecisionReason'], SEBEP)
        self.assertTrue(self.reddedildi(command=['python3', 'aktar.py', 'bagla', '-x', '/a']))

    def test_aktar_baglama_disi_serbest(self):
        for komut in ('python3 aktar.py kuru t1', 'python3 aktar.py uygula t1', 'python3 aktar.py geri t1',
                      'git add bin/aktar.py', 'cat bin/aktar.py', 'grep bagla bin/aktar.py'):
            with self.subTest(komut=komut):
                self.assertFalse(self.reddedildi(command=komut))

    def test_sahip_liste_bicimi(self):
        for liste in (['hafiza', 'oneri-ret', '1a2b3c4c', 'gerekce'], ['hafiza', 'tasi', '/a/c', '/b']):
            with self.subTest(liste=liste):
                self.assertTrue(self.reddedildi(command=liste))
        self.assertTrue(self.reddedildi(input='hafiza tasi /a /b'))

    def test_dosya_aracinda_sahip_denetimi_yok(self):
        yama = '*** Begin Patch\n*** Add File: docs/a.md\n+hafiza tasi /a /b\n*** End Patch\n'
        girdi = {'tool_name': 'apply_patch', 'tool_input': {'input': yama}, 'cwd': str(self.home)}
        env = dict(os.environ, HOME=str(self.home))
        sonuc = subprocess.run([sys.executable, '-I', '-B', str(KOK / 'bin/koru.py'), 'codex'],
                               input=json.dumps(girdi), capture_output=True, text=True, env=env)
        self.assertEqual(sonuc.stdout.strip(), '')

    def test_sahip_komutu_olmayan_serbest(self):
        for komut in ('hafiza oneriler', 'hafiza durum', 'git status', 'git add bin/hafiza bin/tasi.py',
                      'sed -n 1,40p bin/hafiza bin/tasi.py', 'hafiza ara tasi', 'cat bin/tasi.py',
                      'hafiza ara gece', 'hafiza ara panel'):
            with self.subTest(komut=komut):
                self.assertFalse(self.reddedildi(command=komut))


if __name__ == '__main__':
    unittest.main()
