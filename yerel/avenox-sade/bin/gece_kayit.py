"""Gece defteri: karar satırları, eski kopyalar ve aday seçimi."""
import os, json, time, hashlib, secrets
from datetime import datetime
from pathlib import Path
import notlar

GECE_SINIR=80
GECMIS_GUN=5
KILIT_DENEME=3
KILIT_BEKLE=10
GUN=86400

def dizin(root):
    d=Path(root)/'state/gece'
    d.mkdir(mode=0o700,parents=True,exist_ok=True)
    return d

def _defter(root):
    return dizin(root)/'kararlar.jsonl'

def ekle(root,row):
    row=dict(row)
    row.setdefault('id',secrets.token_hex(4))
    row.setdefault('zaman',int(time.time()))
    fd=os.open(_defter(root),os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
    with os.fdopen(fd,'ab') as f:
        os.fchmod(f.fileno(),0o600)
        f.write((json.dumps(row,ensure_ascii=False)+'\n').encode())
        f.flush();os.fsync(f.fileno())
    return row

def satirlar(root):
    p=Path(root)/'state/gece/kararlar.jsonl'
    if not p.exists():return []
    return [json.loads(x) for x in p.read_text(encoding='utf-8').splitlines() if x.strip()]

def eski_sakla(root,raw,simdi):
    d=dizin(root)/'eski'
    d.mkdir(mode=0o700,exist_ok=True)
    p=d/f"{simdi:%Y%m%d-%H%M%S-%f}-{hashlib.sha256(raw).hexdigest()[:12]}.md"
    taban=p
    for k in range(1,1000):
        try:fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:
            if p.read_bytes()==raw:return p.relative_to(Path(root)).as_posix()
            p=taban.with_name(f"{taban.stem}-{k}.md");continue
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(raw);f.flush();os.fsync(f.fileno())
        return p.relative_to(Path(root)).as_posix()
    raise FileExistsError(taban)

def gecmis(root,kimlik,simdi):
    esik=simdi.timestamp()-GECMIS_GUN*GUN
    out=[]
    for r in satirlar(root):
        if r.get('kimlik')!=kimlik or r.get('tur')=='ozet':continue
        geri=r.get('durum')=='geri_alindi'
        if r['zaman']<esik and not geri:continue
        out.append(dict(zaman=datetime.fromtimestamp(r['zaman'],simdi.tzinfo).isoformat(timespec='minutes'),
                        karar=r.get('karar'),durum=r.get('durum'),
                        gerekce='sahip geri aldı' if geri else r.get('gerekce')))
    return out

KARAR_DURUMLARI=('uygulandi','geri_alindi','private')

def adaylar(root,simdi,sinir=GECE_SINIR):
    son={}
    for r in satirlar(root):
        if r.get('tur')!='ozet' and r.get('durum') in KARAR_DURUMLARI:son[r['kimlik']]=r
    simdi_ts=simdi.timestamp()
    gruplar=([],[],[],[])
    for n in notlar.tara(Path(root)/'vault'):
        if n.kapsam=='gun':continue
        if n.kapsam=='proje' and n.proje and not Path(n.proje).is_dir():continue
        s=son.get(n.kimlik)
        if s is None:
            gruplar[1].append((0 if n.yukle=='her-zaman' else 1,n.mtime,n))
            continue
        sha=hashlib.sha256(n.yol.read_bytes()).hexdigest()
        if sha!=s.get('sonuc_sha'):
            gruplar[0].append((-n.mtime,n))
        elif s['durum']!='uygulandi':continue
        elif simdi_ts-s['zaman']>=GECMIS_GUN*GUN:
            gruplar[2 if n.yukle=='her-zaman' else 3].append((s['zaman'],n))
    sirali=[x[-1] for x in sorted(gruplar[0],key=lambda x:x[:-1])]
    sirali+=[x[-1] for x in sorted(gruplar[1],key=lambda x:x[:2])]
    for g in gruplar[2:]:sirali+=[x[-1] for x in sorted(g,key=lambda x:x[0])]
    return sirali[:sinir]
