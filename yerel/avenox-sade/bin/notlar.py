"""Ortak not okuyucu: kasadaki Markdown notlarını okur, ön bilgisini motorla aynı kuralla ayrıştırır."""
import json,os,re,sys,unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator
import istemci
sys.path.insert(0,str(istemci.D/'template/.claude/scripts'))
from beyin_v3_sync import parse
from beyin_v3 import RETIRED_STATUSES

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
        m=re.search(r'^# +(.+?)\s*$',govde,re.M)
        baslik=m[1] if m else gercek.stem
    return Not(rel.as_posix(),kok/rel,baslik.strip(),_metin(ob.get('kapsam')) or 'genel',_metin(ob.get('proje')) or None,
               _metin(ob.get('yukle')) or 'arandiginda',_metin(ob.get('ozet')),_metin(ob.get('durum')) or 'etkin',
               _metin(ob.get('preference_until')),govde,ob)

def arsivde(n:Not)->bool:
    return n.durum=='arsiv' or str(n.on_bilgi.get('status','')).strip().lower() in RETIRED_STATUSES

def tara(vault:Path,*,arsiv:bool=False)->Iterator[Not]:
    kok=Path(vault)
    for ust in KOKLER:
        taban=kok/ust
        if taban.is_symlink() or not taban.is_dir():continue
        for dizin,altlar,dosyalar in os.walk(taban):
            altlar[:]=sorted(a for a in altlar if not a.startswith('.'))
            for ad in sorted(dosyalar):
                if ad.startswith('.') or not ad.endswith('.md'):continue
                try:n=oku(kok,Path(dizin)/ad)
                except (ValueError,OSError):continue
                if arsivde(n)==arsiv:yield n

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

def dosya_adi(baslik:str)->str:
    ad=''.join(c for c in baslik if c not in _YASAK and unicodedata.category(c)!='Cc')
    ad=' '.join(ad.split()).lstrip('. ')[:100].rstrip(' .')
    if not ad:ad='adsiz'
    kok,nokta,son=ad.partition('.')
    if _AYGIT.fullmatch(kok.rstrip(' .')):ad=kok+' not'+nokta+son
    return ad+'.md'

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
    if son is None:return yeni+metin
    return yeni+''.join(satirlar[son+1:])

def on_bilgi_farki(metin:str,alanlar:dict)->tuple[str,str]:
    satirlar,son=_bol(metin)
    eski,yeni=_yeni_blok(satirlar,son,alanlar)
    if son is None:
        if not satirlar:raise ValueError('boş metin')
        eski=satirlar[0];yeni=yeni+eski
    if not eski or metin.count(eski)!=1:raise ValueError('eski parça tam bir kez geçmiyor')
    return eski,yeni
