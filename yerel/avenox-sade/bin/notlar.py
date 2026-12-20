"""Ortak not okuyucu: kasadaki Markdown notlarını okur, ön bilgisini motorla aynı kuralla ayrıştırır."""
import json,os,re,sys,unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator
import istemci
_MOTOR=str(istemci.D/'template/.claude/scripts')
if _MOTOR not in sys.path:sys.path.insert(0,_MOTOR)
from beyin_v3_sync import parse
from beyin_v3 import RETIRED_STATUSES,_status_word,_status_value

KOKLER=('notes','wiki','arsiv')

@dataclass(frozen=True)
class Not:
    kimlik:str
    yol:Path
    baslik:str
    kapsam:str
    proje:str|None
    yukle:str
    ozet:str|None
    durum:str
    bitis:str|None
    govde:str
    on_bilgi:dict
    mtime:float=0.0

def _metin(v):
    return None if v is None else str(v)

def oku(vault:Path,yol:Path)->Not:
    kok=Path(vault).resolve()
    yol=Path(yol)
    yol=yol if yol.is_absolute() else kok/yol
    if yol.is_symlink():raise ValueError('sembolik bağlantı okunmaz')
    gercek=yol.resolve()
    try:rel=gercek.relative_to(kok)
    except ValueError:raise ValueError('depo dışı yol') from None
    st=gercek.stat()
    if not gercek.is_file() or st.st_nlink!=1:raise ValueError('düz dosya değil ya da sabit bağlantılı')
    metin=gercek.read_text(encoding='utf-8')
    try:ob,govde=parse(metin)
    except ValueError:ob,govde={},metin
    if not isinstance(ob,dict):ob,govde={},metin
    baslik=_metin(ob.get('title')) or ''
    if not baslik.strip():
        m=re.search(r'^# +(\S.*?)\s*$',govde,re.M)
        baslik=m[1] if m else gercek.stem
    return Not(rel.as_posix(),kok/rel,baslik.strip(),_metin(ob.get('kapsam')) or 'genel',_metin(ob.get('proje')) or None,
               _metin(ob.get('yukle')) or 'arandiginda',_metin(ob.get('ozet')),_metin(ob.get('durum')) or 'etkin',
               _metin(ob.get('preference_until')),govde,ob,st.st_mtime)

def arsivde(n:Not)->bool:
    return n.durum=='arsiv' or _status_word(n.on_bilgi) in RETIRED_STATUSES

def emekli_kaydi(ob:dict)->bool:
    """Motorun okuduğu kuralla (status, boşsa durum) kayıt emekli mi."""
    return _status_word(ob) in RETIRED_STATUSES

def durum_degeri(ob:dict):
    """Motorun okuduğu ham durum değeri (status, boşsa durum)."""
    return _status_value(ob)

def emekli_mi(deger)->bool:
    return _status_word({'status':deger}) in RETIRED_STATUSES

def _gez(vault:Path)->Iterator[Not]:
    kok=Path(vault)
    for ust in KOKLER:
        taban=kok/ust
        if taban.is_symlink() or not taban.is_dir():continue
        for dizin,altlar,dosyalar in os.walk(taban):
            altlar[:]=sorted(a for a in altlar if not a.startswith('.'))
            for ad in sorted(dosyalar):
                if ad.startswith('.') or not ad.endswith('.md'):continue
                try:yield oku(kok,Path(dizin)/ad)
                except (ValueError,OSError):continue

def tara(vault:Path,*,arsiv:bool=False)->Iterator[Not]:
    for n in _gez(vault):
        if arsivde(n)==arsiv:yield n

def tara_hepsi(vault:Path)->tuple[list[Not],list[Not]]:
    """Tek geçişte (etkin notlar, arşiv notları)."""
    etkin,arsiv=[],[]
    for n in _gez(vault):(arsiv if arsivde(n) else etkin).append(n)
    return etkin,arsiv

def bugun_gecerli(n:Not,simdi:datetime)->bool:
    if n.kapsam!='gun' or not n.bitis:return False
    try:b=datetime.fromisoformat(n.bitis.strip().replace('Z','+00:00'))
    except ValueError:return False
    return b.astimezone()>simdi.astimezone()

def seviye_sirasi(n:Not,seviyeler:list[Path])->int|None:
    if n.kapsam in ('proje','gun') and n.proje:
        for i,s in enumerate(seviyeler):
            if Path(s)==Path(n.proje):return i
        return None
    return len(seviyeler)

_YASAK=set('/\\:*?"<>|#^[]')
_AYGIT=re.compile(r'(?i)(?:con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³⁰⁴-⁹]|lpt[0-9¹²³⁰⁴-⁹])')

def _kes(ad,bayt):
    while len(ad.encode('utf-8'))>bayt:ad=ad[:-1]
    return ad

def dosya_adi(baslik:str)->str:
    ad=''.join(c for c in baslik if c not in _YASAK and unicodedata.category(c)!='Cc')
    ad=' '.join(ad.split()).lstrip('. ')
    kok,nokta,son=ad.partition('.')
    if _AYGIT.fullmatch(kok.rstrip(' .')):ad=kok+' not'+nokta+son
    ad=_kes(ad[:100],200).rstrip(' .')
    return (ad or 'adsiz')+'.md'

# --- ön bilgi yazma ---
_ANAHTAR=re.compile(r'([^\W\d][\w-]*):')

def _bol(metin):
    """(satırlar, kapanış satırı indeksi) ya da (satırlar, None) ön bilgi yoksa."""
    satirlar=metin.splitlines(keepends=True)
    if not satirlar or satirlar[0].lstrip('﻿').strip()!='---':return satirlar,None
    son=next((i for i in range(1,len(satirlar)) if satirlar[i].strip()=='---'),None)
    if son is None:raise ValueError('kapanmayan ön bilgi')
    return satirlar,son

def _json_blok(ob,nl):
    return '---'+nl+json.dumps(ob,ensure_ascii=False,indent=2).replace('\n',nl)+nl+'---'+nl

def _yaml_satirlari(anahtar,deger,nl):
    if deger is None:return []
    if isinstance(deger,(list,tuple)):
        if not deger:return [anahtar+': []'+nl]
        return [anahtar+':'+nl]+['  - '+json.dumps(v,ensure_ascii=False)+nl for v in deger]
    return [anahtar+': '+json.dumps(deger,ensure_ascii=False)+nl]

def _yeni_blok(satirlar,son,alanlar):
    """(eski blok, yeni blok); ön bilgi yoksa eski blok ''."""
    if son is None:
        nl='\r\n' if satirlar and satirlar[0].endswith('\r\n') else '\n'
        ob={k:v for k,v in alanlar.items() if v is not None}
        return '',(_json_blok(ob,nl) if ob else '')
    nl='\r\n' if satirlar[0].endswith('\r\n') else '\n'
    eski=''.join(satirlar[:son+1])
    baslik=''.join(satirlar[1:son]).strip()
    if baslik.startswith('{'):
        ob=json.loads(baslik)
        if not isinstance(ob,dict):raise ValueError('ön bilgi nesne olmalı')
        for k,v in alanlar.items():
            if v is None:ob.pop(k,None)
            else:ob[k]=v
        return eski,_json_blok(ob,nl)
    govde=satirlar[1:son]
    cikti,yazildi,i=[],set(),0
    while i<len(govde):
        m=_ANAHTAR.match(govde[i])
        j=i+1
        if m:
            while j<len(govde) and govde[j][:1] in (' ','\t'):j+=1
            if m[1] in alanlar:
                if m[1] not in yazildi:cikti+=_yaml_satirlari(m[1],alanlar[m[1]],nl)
                yazildi.add(m[1])
                i=j;continue
        cikti+=govde[i:j];i=j
    for k,v in alanlar.items():
        if k not in yazildi:cikti+=_yaml_satirlari(k,v,nl)
    return eski,satirlar[0]+''.join(cikti)+satirlar[son]

def on_bilgi_yaz(metin:str,alanlar:dict)->str:
    satirlar,son=_bol(metin)
    eski,yeni=_yeni_blok(satirlar,son,alanlar)
    sonuc=yeni+metin if son is None else yeni+''.join(satirlar[son+1:])
    # motorun ayrıştıramayacağı ön bilgi yazılmaz: alanlar motor `parse` ile geri okunur
    try:ob,_=parse(sonuc)
    except ValueError as e:raise ValueError('motor ön bilgiyi ayrıştıramıyor: %s'%e) from None
    if not isinstance(ob,dict):raise ValueError('motor ön bilgiyi nesne olarak okumuyor')
    for k,v in alanlar.items():
        if v is not None and ob.get(k)!=v:raise ValueError('ön bilgi alanı geri okunamadı: '+k)
    return sonuc

def on_bilgi_farki(metin:str,alanlar:dict)->tuple[str,str]:
    satirlar,son=_bol(metin)
    eski,yeni=_yeni_blok(satirlar,son,alanlar)
    if son is None:
        if not satirlar:raise ValueError('boş metin')
        eski=satirlar[0];yeni=yeni+eski
    if not eski or metin.count(eski)!=1:raise ValueError('eski parça tam bir kez geçmiyor')
    return eski,yeni
