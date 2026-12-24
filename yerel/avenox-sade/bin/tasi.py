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

def _kok(yol,eskiler):
    return next((k for k in eskiler if _eslesir(yol,k)),None)

def _satirlar(path):
    if not path.exists():return []
    return [json.loads(x) for x in path.read_text(encoding='utf-8').splitlines() if x.strip()]

def _yeniden_yaz(path,rows):
    tmp=path.with_name(path.name+'.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows).encode())
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def planla(root,eski,yeni):
    root=Path(root)
    if not (eski.is_absolute() and yeni.is_absolute()):raise TasiHatasi('Yollar mutlak olmalı.')
    eski=Path(os.path.normpath(eski))
    formlar=[eski]
    if eski.parent.exists():
        c=eski.parent.resolve(strict=True)/eski.name
        if c!=eski:formlar.append(c)
    def _kontrol(y):
        for k in formlar:
            if k==y:raise TasiHatasi('Eski ve yeni aynı.')
            if y.is_relative_to(k):raise TasiHatasi('Yeni klasör eskinin altında olamaz.')
    _kontrol(Path(os.path.normpath(yeni)))
    if not yeni.is_dir():raise TasiHatasi('Yeni klasör bulunamadı.')
    yeni=yeni.resolve(strict=True)
    _kontrol(yeni)
    if any(k.exists() for k in formlar):raise TasiHatasi('Eski klasör hâlâ duruyor; önce klasörün adını değiştir.')
    eskiler=[str(k) for k in formlar]
    y=str(yeni)
    eslem={k:y for k in eskiler}
    plan,reddedilecek=[],[]
    vault=root/'vault'
    for arsiv in (False,True):
        for n in notlar.tara(vault,arsiv=arsiv):
            k=_kok(n.proje,eskiler) if n.proje else None
            if k is None:continue
            yol=_esle(n.proje,k,y)
            eslem[n.proje]=yol
            raw=n.yol.read_bytes()
            metin=raw.decode('utf-8')
            sha=hashlib.sha256(raw).hexdigest()
            old,new=notlar.on_bilgi_farki(metin,dict(proje=yol))
            tam=metin.replace(old,new,1)
            if motor_reddeder(n.kimlik) or redact(tam,root/'state')[1]>0:reddedilecek.append(n.kimlik)
            plan.append((n.kimlik,sha,old,new))
    oneri=0
    for r in _satirlar(root/'pool.jsonl'):
        p=r.get('proje')
        k=_kok(p,eskiler) if p else None
        if k:eslem[p]=_esle(p,k,y)
    anahtar={fihrist.key(Path(a)):fihrist.key(Path(b)) for a,b in eslem.items()}
    karar=sum(1 for r in _satirlar(root/'audit.jsonl') if r.get('project') in anahtar)
    for r in _satirlar(root/'pool.jsonl'):
        if (r.get('proje') and _kok(r['proje'],eskiler)) or r.get('project') in anahtar:oneri+=1
    return dict(eskiler=eskiler,yeni=yeni,notlar=plan,eslem=eslem,reddedilecek=reddedilecek,karar_sayisi=karar,oneri_sayisi=oneri,anahtar=anahtar)

def _yedekle(root,yedek_dizin):
    yedek_dizin=Path(yedek_dizin)
    yeni=not yedek_dizin.exists()
    yedek_dizin.mkdir(parents=True,exist_ok=True,mode=0o700)
    if yeni:yedek_dizin.chmod(0o700)
    yol=yedek_dizin/('tasi-'+time.strftime('%Y%m%d-%H%M%S')+'-%06d'%(time.time_ns()//1000%1000000)+'.tar.gz')
    fd=os.open(yol,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f,tarfile.open(fileobj=f,mode='w:gz') as t:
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
                yan=root/f'{ad}.tasi-geri-{ts}' if hedef.exists() else None
                if yan:os.rename(hedef,yan)
                try:os.rename(tmp/ad,hedef)
                except BaseException:
                    if yan:os.rename(yan,hedef)
                    raise
            elif hedef.is_dir() and not hedef.is_symlink():shutil.rmtree(hedef)
            elif hedef.exists() or hedef.is_symlink():hedef.unlink()
    finally:shutil.rmtree(tmp,True)

def uygula(root,eski,yeni,yedek_dizin):
    root=Path(root)
    p=planla(root,eski,yeni)
    yeni=p['yeni']
    if p['reddedilecek']:
        raise TasiHatasi('Taşınamayan notlar var, hiçbir şey yazılmadı: '+', '.join(p['reddedilecek']))
    if not (p['notlar'] or p['karar_sayisi'] or p['oneri_sayisi']):
        return dict(notlar=0,kararlar=0,oneriler=0,yedek=None)
    yedek=_yedekle(root,yedek_dizin)
    try:
        _yaz(root,p,yeni)
    except Exception as ex:
        try:_geri_yukle(root,yedek,time.strftime('%Y%m%d-%H%M%S')+'-%06d'%(time.time_ns()//1000%1000000))
        except Exception as ex2:
            raise TasiHatasi('Taşıma yarım kaldı ve geri yükleme başarısız; yedekten elle geri yükle: '+yedek) from ex2
        raise TasiHatasi('Taşıma yarım kaldı, her şey yedekten geri yüklendi. Yedek: '+yedek) from ex
    return dict(notlar=len(p['notlar']),kararlar=p['karar_sayisi'],oneriler=p['oneri_sayisi'],yedek=yedek)

def _yaz(root,p,yeni):
    for kimlik,sha,old,new in p['notlar']:
        res=istemci.engine(root,['note-edit','--file','-'],dict(source=kimlik,expected_sha256=sha,edits=[dict(old=old,new=new)]))
        if res.get('status')!='written':raise TasiHatasi('Motor notu yazmadı.')
    if p['notlar']:
        s=istemci.engine(root,['sync'],timeout=600)
        if s.get('status')!='succeeded' or s.get('conflicts'):raise TasiHatasi('Eşitleme çakıştı.')
    y,anahtar=str(yeni),p['anahtar']
    if p['karar_sayisi']:
        _yeniden_yaz(root/'audit.jsonl',[dict(r,project=anahtar[r['project']]) if r.get('project') in anahtar else r for r in _satirlar(root/'audit.jsonl')])
    if p['oneri_sayisi']:
        cikti=[]
        for r in _satirlar(root/'pool.jsonl'):
            k=_kok(r['proje'],p['eskiler']) if r.get('proje') else None
            if k:
                yol=_esle(r['proje'],k,y)
                r=dict(r,proje=yol,project=fihrist.key(Path(yol)))
            elif r.get('project') in anahtar:r=dict(r,project=anahtar[r['project']])
            cikti.append(r)
        _yeniden_yaz(root/'pool.jsonl',cikti)
