"""Sıralı arama: motor adaylarını bulunulan projeye göre yeniden sıralar."""
from pathlib import Path
import fihrist,istemci,notlar

def ara(root:Path,sorgu:str,cwd:Path,*,arsiv:bool=False,limit:int=8,motor=istemci.engine)->list[dict]:
    root=Path(root)
    args=['context','--list','--strip-fillers','--limit','32']
    if arsiv:  # motor `--status`u tam eşleştirir; emekli her değer ayrı verilir
        for s in sorted(notlar.RETIRED_STATUSES):args+=['--status',s]
    out=motor(root,[*args,'--',sorgu])
    seviyeler=list(fihrist.levels(Path(cwd)))
    adaylar=[]
    for sira,k in enumerate(out.get('records',[])):
        try:n=notlar.oku(root/'vault',k['source'])
        except (ValueError,OSError,KeyError):continue
        if notlar.arsivde(n)!=arsiv:continue
        yakin=notlar.seviye_sirasi(n,seviyeler) is not None
        etiket=None if yakin else 'başka proje: '+Path(n.proje).name
        grup=0 if (yakin or arsiv) else 1
        adaylar.append(((grup,-float(k.get('score') or 0),sira),
                        dict(kimlik=n.kimlik,baslik=n.baslik,parca=(k.get('text') or '').strip(),etiket=etiket)))
    if arsiv:adaylar.sort(key=lambda a:a[0][2])  # kapsam sıralaması yok, motor sırası
    else:adaylar.sort(key=lambda a:a[0])
    return [a[1] for a in adaylar[:limit]]
