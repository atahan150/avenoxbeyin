"""Bekçi yazım dondurması. Kilit dosyası varken öneri kabul edilmez."""
import sys
from pathlib import Path
from datetime import datetime
DONDURMA_METNI='Taşıma sürüyor, kayıt yapılmadı.'

def _lock(root):return root/'state/tasima.lock'
def dondur(root):
    p=_lock(root)
    p.parent.mkdir(mode=0o700,exist_ok=True)
    p.write_text(datetime.now().astimezone().isoformat()+'\n')
def coz(root):_lock(root).unlink(missing_ok=True)
def donuk(root):return _lock(root).exists()

if __name__=='__main__':
    root=Path.home()/'Genel/ikinci-beyin/bekci'
    if sys.argv[1:] not in (['dondur'],['coz']):sys.exit('kullanım: kes.py dondur|coz')
    (dondur if sys.argv[1]=='dondur' else coz)(root)
