#!/usr/bin/env python3
"""Geçiş ölçüm aracı: soru kümesini yeni aramadan ve açılış fihristinden geçirir."""
import json,sys,time
from datetime import datetime
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import ara,fihrist,istemci

TURLER=('genel','proje','arsiv')

def olc(root:Path,sorular:Path,cwd_kok:Path)->dict:
    """Sorular dosyasını (JSONL: soru, beklenen, tur, cwd) ölçer.

    Her soru kendi `cwd` alanıyla aranır. `cwd_kok` yalnız fihrist boyutu içindir:
    `fihrist.index(cwd_kok, root, ...)` near/above/all için bu klasörden kurulur.
    `sure_ms`: sync = kökte tek motor eşitlemesi, ara_ort = soru başına ortalama arama,
    fihrist = tek `all` fihrist kurulumu (ms). `etiket_ihlali`: etiketli (başka proje)
    bir sonucun etiketsiz sonuçtan önce geldiği arama sayısı."""
    root=Path(root)
    satirlar=[json.loads(s) for s in Path(sorular).read_text(encoding='utf-8').splitlines() if s.strip()]
    t=time.perf_counter()
    istemci.engine(root,['sync'],timeout=600)
    sync_ms=(time.perf_counter()-t)*1000
    bulunan={k:0 for k in TURLER};toplam={k:0 for k in TURLER}
    ihlal=0;toplam_ms=0.0
    for q in satirlar:
        tur=q['tur']
        toplam[tur]=toplam.get(tur,0)+1
        t=time.perf_counter()
        sonuc=ara.ara(root,q['soru'],Path(q['cwd']),arsiv=tur=='arsiv',limit=8)
        toplam_ms+=(time.perf_counter()-t)*1000
        if any(x['baslik']==q['beklenen'] for x in sonuc[:5]):bulunan[tur]=bulunan.get(tur,0)+1
        etiketli=False
        for x in (sonuc if tur!='arsiv' else ()):  # arşiv motor sırasında, kapsam sıralaması yok
            if x['etiket']:etiketli=True
            elif etiketli:ihlal+=1;break
    simdi=datetime.now().astimezone()
    boyut={}
    for part in ('near','above','all'):
        t=time.perf_counter()
        metin=fihrist.index(Path(cwd_kok),root,9000 if part!='all' else 16000,part,simdi)
        fih_ms=(time.perf_counter()-t)*1000
        boyut[part]=fihrist.units(metin)
    return {'bulunan':bulunan,'toplam':toplam,'etiket_ihlali':ihlal,
            'sure_ms':{'sync':round(sync_ms,1),'ara_ort':round(toplam_ms/len(satirlar),1) if satirlar else 0.0,
                       'fihrist':round(fih_ms,1)},
            'fihrist_birim':boyut}

def main(argv):
    if not argv or argv[0].startswith('-'):
        sys.exit('kullanım: olc.py <sorular.jsonl> [--root R] [--cwd-kok C]')
    root=Path.home()/'Genel/ikinci-beyin/bekci';kok=Path.home()/'Genel'
    a=argv[1:]
    while a:
        if a[0]=='--root' and len(a)>1:root=Path(a[1]);a=a[2:]
        elif a[0]=='--cwd-kok' and len(a)>1:kok=Path(a[1]);a=a[2:]
        else:sys.exit('bilinmeyen argüman: '+a[0])
    print(json.dumps(olc(root,Path(argv[0]),kok),ensure_ascii=False,indent=2))

if __name__=='__main__':main(sys.argv[1:])
