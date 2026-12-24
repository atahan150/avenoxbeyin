"""Klasör adı değişimi: notların, kararların ve önerilerin proje yolunu yedekli, ya hep ya hiç taşır."""
import os, json, time, hashlib, tarfile, tempfile, shutil
from pathlib import Path
import istemci, notlar, fihrist
from istemci import redact
from beyin_v3_source_paths import EXCLUDED_DIRS, EXCLUDED_FILES
from beyin_v3 import sensitive_source

class TasiHatasi(ValueError):pass

def motor_reddeder(kimlik):
    f=[p.casefold() for p in kimlik.split('/')]
    return (f[-1] in EXCLUDED_FILES or f[-1].startswith('setup-') or
            any(p in EXCLUDED_DIRS for p in f[:-1]) or sensitive_source(kimlik))

def _eslesir(yol,eski):
    return yol==eski or yol.startswith(eski+'/')

def _esle(yol,eski,yeni):
    return yeni+yol[len(eski):]

def _satirlar(path):
    if not path.exists():return []
    return [json.loads(x) for x in path.read_text(encoding='utf-8').splitlines() if x.strip()]

def _yeniden_yaz(path,rows):
    tmp=path.with_name(path.name+'.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    try:
        os.write(fd,''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows).encode())
        os.fsync(fd)
    finally:os.close(fd)
    os.replace(tmp,path)

def _anahtar(yol,eski,yeni):
    return fihrist.key(Path(yol)),fihrist.key(Path(_esle(yol,eski,yeni)))

def planla(root,eski,yeni):
    root=Path(root)
    if not (eski.is_absolute() and yeni.is_absolute()):raise TasiHatasi('Yollar mutlak olmalı.')
    eski=Path(os.path.normpath(eski))
    yeni=Path(os.path.normpath(yeni))
    def _kontrol():
        if eski==yeni:raise TasiHatasi('Eski ve yeni aynı.')
        if yeni.is_relative_to(eski):raise TasiHatasi('Yeni klasör eskinin altında olamaz.')
    _kontrol()
    if not yeni.is_dir():raise TasiHatasi('Yeni klasör bulunamadı.')
    yeni=yeni.resolve(strict=True)
    _kontrol()
    if eski.exists():raise TasiHatasi('Eski klasör hâlâ duruyor; önce klasörün adını değiştir.')
    e,y=str(eski),str(yeni)
    eslem={e:y}
    plan,reddedilecek=[],[]
    vault=root/'vault'
    for arsiv in (False,True):
        for n in notlar.tara(vault,arsiv=arsiv):
            if not n.proje or not _eslesir(n.proje,e):continue
            yol=_esle(n.proje,e,y)
            eslem[n.proje]=yol
            metin=n.yol.read_text(encoding='utf-8')
            sha=hashlib.sha256(n.yol.read_bytes()).hexdigest()
            old,new=notlar.on_bilgi_farki(metin,dict(proje=yol))
            tam=metin.replace(old,new,1)
            if motor_reddeder(n.kimlik) or redact(tam,root/'state')[1]>0:reddedilecek.append(n.kimlik)
            plan.append((n.kimlik,sha,old,new))
    oneri=0
    for r in _satirlar(root/'pool.jsonl'):
        p=r.get('proje')
        if p and _eslesir(p,e):eslem[p]=_esle(p,e,y)
    anahtar={}
    for eyol,yyol in eslem.items():
        a,b=_anahtar(eyol,e,y)
        anahtar[a]=b
    karar=sum(1 for r in _satirlar(root/'audit.jsonl') if r.get('project') in anahtar)
    for r in _satirlar(root/'pool.jsonl'):
        if (r.get('proje') and _eslesir(r['proje'],e)) or r.get('project') in anahtar:oneri+=1
    return dict(eski=eski,yeni=yeni,notlar=plan,eslem=eslem,reddedilecek=reddedilecek,karar_sayisi=karar,oneri_sayisi=oneri,anahtar=anahtar)

def _yedekle(root,yedek_dizin):
    yedek_dizin=Path(yedek_dizin)
    yedek_dizin.mkdir(parents=True,exist_ok=True)
    yol=yedek_dizin/('tasi-'+time.strftime('%Y%m%d-%H%M%S')+'.tar.gz')
    with tarfile.open(yol,'w:gz') as t:
        for ad in ('vault','state','audit.jsonl','pool.jsonl'):
            if (root/ad).exists():t.add(root/ad,arcname=ad)
    return str(yol)

def _geri_yukle(root,yedek,ts):
    tmp=Path(tempfile.mkdtemp(dir=root))
    try:
        with tarfile.open(yedek) as t:
            adlar={n.split('/')[0] for n in t.getnames()}
            t.extractall(tmp,filter='data')
        for ad in ('vault','state','audit.jsonl','pool.jsonl'):
            hedef=root/ad
            if ad in adlar:
                if hedef.exists():os.rename(hedef,root/f'{ad}.tasi-geri-{ts}')
                os.rename(tmp/ad,hedef)
            elif hedef.exists():hedef.unlink()
    finally:shutil.rmtree(tmp,True)

def uygula(root,eski,yeni,yedek_dizin):
    root=Path(root)
    p=planla(root,eski,yeni)
    eski,yeni=p['eski'],p['yeni']
    if p['reddedilecek']:
        raise TasiHatasi('Taşınamayan notlar var, hiçbir şey yazılmadı: '+', '.join(p['reddedilecek']))
    if not (p['notlar'] or p['karar_sayisi'] or p['oneri_sayisi']):
        return dict(notlar=0,kararlar=0,oneriler=0,yedek=None)
    yedek=_yedekle(root,yedek_dizin)
    try:
        _yaz(root,p,eski,yeni)
    except Exception as ex:
        try:_geri_yukle(root,yedek,time.strftime('%Y%m%d-%H%M%S'))
        except Exception:
            raise TasiHatasi('Taşıma yarım kaldı ve geri yükleme başarısız; yedekten elle geri yükle: '+yedek) from ex
        raise TasiHatasi('Taşıma yarım kaldı, her şey yedekten geri yüklendi. Yedek: '+yedek) from ex
    return dict(notlar=len(p['notlar']),kararlar=p['karar_sayisi'],oneriler=p['oneri_sayisi'],yedek=yedek)

def _yaz(root,p,eski,yeni):
    for kimlik,sha,old,new in p['notlar']:
        res=istemci.engine(root,['note-edit','--file','-'],dict(source=kimlik,expected_sha256=sha,edits=[dict(old=old,new=new)]))
        if res.get('status')!='written':raise TasiHatasi('Motor notu yazmadı.')
    if p['notlar']:
        s=istemci.engine(root,['sync'],timeout=600)
        if s.get('status')!='succeeded' or s.get('conflicts'):raise TasiHatasi('Eşitleme çakıştı.')
    e,y,anahtar=str(eski),str(yeni),p['anahtar']
    if p['karar_sayisi']:
        _yeniden_yaz(root/'audit.jsonl',[dict(r,project=anahtar[r['project']]) if r.get('project') in anahtar else r for r in _satirlar(root/'audit.jsonl')])
    if p['oneri_sayisi']:
        cikti=[]
        for r in _satirlar(root/'pool.jsonl'):
            if r.get('proje') and _eslesir(r['proje'],e):
                yol=_esle(r['proje'],e,y)
                r=dict(r,proje=yol,project=fihrist.key(Path(yol)))
            elif r.get('project') in anahtar:r=dict(r,project=anahtar[r['project']])
            cikti.append(r)
        _yeniden_yaz(root/'pool.jsonl',cikti)
