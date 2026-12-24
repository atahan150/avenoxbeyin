"""Öneri havuzu: bütün projelerin önerileri tek listede; sahibin ret ve kabul kararları."""
import os, json, time, hashlib
from pathlib import Path
import notlar, yonet

class HavuzHatasi(ValueError):pass

def kimlik(row):
    return hashlib.sha256(f"{row['time']}\n{row['text']}".encode()).hexdigest()[:8]

def _oku(path):
    if not path.exists():return []
    return [json.loads(x) for x in path.read_text(encoding='utf-8').splitlines() if x.strip()]

def satirlar(root):
    return [dict(r,id=kimlik(r)) for r in _oku(Path(root)/'pool.jsonl')]

def kararlar(root):
    out={}
    for k in _oku(Path(root)/'pool-kararlar.jsonl'):out.setdefault(k['id'],k)
    return out

def bekleyenler(root):
    k=kararlar(root)
    return [r for r in satirlar(root) if r['id'] not in k]

def _ekle(root,row):
    fd=os.open(Path(root)/'pool-kararlar.jsonl',os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
    with os.fdopen(fd,'ab') as f:
        f.write((json.dumps(row,ensure_ascii=False)+'\n').encode())
        f.flush();os.fsync(f.fileno())

def _bul(root,oid):
    row=next((r for r in satirlar(root) if r['id']==oid),None)
    if row is None:raise HavuzHatasi('Öneri bulunamadı.')
    if oid in kararlar(root):raise HavuzHatasi('Bu öneri için zaten karar verilmiş.')
    return row

def ret(root,oid,gerekce):
    if not gerekce.strip():raise HavuzHatasi('Gerekçe boş olamaz.')
    _bul(root,oid)
    _ekle(root,dict(id=oid,outcome='ret',reason=gerekce.strip(),time=int(time.time())))

def kabul(root,oid,kapsam):
    if kapsam not in ('proje','genel'):raise HavuzHatasi('Kapsam proje ya da genel olmalı.')
    row=_bul(root,oid)
    title=(row.get('title') or '').strip()
    if not title:raise HavuzHatasi('Başlıksız eski öneri kabul edilemez; yalnız reddedilebilir.')
    if kapsam=='proje' and not row.get('proje'):raise HavuzHatasi('Proje yolu bilinmeyen öneri proje kapsamıyla kabul edilemez.')
    ref=next((a['ref'] for a in _oku(Path(root)/'audit.jsonl') if a.get('outcome')=='oneri-kabul' and a.get('reason')==f'öneri {oid}'),None)
    now=int(time.time())
    if ref is None:
        try:yonet.safe(root,row)
        except yonet.Sensitive:raise HavuzHatasi('Öneri hassas bilgi içeriyor; kabul edilmedi.') from None
        ref=yonet.yaz_not(root,'project' if kapsam=='proje' else 'global',row['text'],title,'arandiginda','-',row['proje'] if kapsam=='proje' else None)
        yonet.audit(root,dict(outcome='oneri-kabul',ref=ref,reason=f'öneri {oid}',time=now,project=row.get('project')))
    _ekle(root,dict(id=oid,outcome='kabul',reason=kapsam,time=now,ref=ref))
    return ref

def klasorsuz(root):
    out={}
    for n in notlar.tara(Path(root)/'vault'):
        if n.proje and not Path(n.proje).is_dir():out[n.proje]=out.get(n.proje,0)+1
    return out
