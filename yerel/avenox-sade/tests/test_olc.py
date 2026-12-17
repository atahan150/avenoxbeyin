import sys, json, shutil, tempfile, unittest
from pathlib import Path
from unittest import mock
BIN=Path(__file__).resolve().parents[1]/'bin'
sys.path.insert(0,str(BIN))
import istemci, olc

def ob(**k):
    return '---\n'+json.dumps(k,ensure_ascii=False)+'\n---\n'

class Olc(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree,self.tmp,True)
        self.root=self.tmp/'bekci'
        self.root.mkdir(mode=0o700)
        self.home=self.tmp/'home'
        self.cwd=self.home/'is'/'proje'
        self.cwd.mkdir(parents=True)
        p=mock.patch.object(Path,'home',return_value=self.home)
        p.start();self.addCleanup(p.stop)
        istemci.engine(self.root,['init'])
    def yaz(self,ad,metin):
        p=self.root/'vault'/'notes'/ad
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(metin,encoding='utf-8')
    def test_olc_sayar(self):
        self.yaz('a.md','# Kahve kuralı\n\n'+'kahve sabah içilir\n')
        self.yaz('b.md',ob(kapsam='proje',proje=str(self.cwd))+'# Cay kuralı\n\ncay aksam icilir\n')
        self.yaz('c.md',ob(durum='arsiv')+'# Eski sakız\n\nsakız eski not\n')
        S=lambda s,b,t:json.dumps({'soru':s,'beklenen':b,'tur':t,'cwd':str(self.cwd)},ensure_ascii=False)
        sor=self.tmp/'sorular.jsonl'
        sor.write_text('\n'.join([S('kahve','Kahve kuralı','genel'),S('cay','Cay kuralı','proje'),
            S('sakız','Eski sakız','arsiv'),S('kahve','Yok böyle not','genel')])+'\n',encoding='utf-8')
        r=olc.olc(self.root,sor,self.cwd)
        self.assertEqual(r['toplam'],{'genel':2,'proje':1,'arsiv':1})
        self.assertEqual(r['bulunan'],{'genel':1,'proje':1,'arsiv':1})
        self.assertEqual(r['etiket_ihlali'],0)
        self.assertEqual(set(r['sure_ms']),{'sync','ara_ort','fihrist'})
        self.assertEqual(set(r['fihrist_birim']),{'near','above','all'})
        self.assertGreater(r['fihrist_birim']['all'],0)
        json.dumps(r)
