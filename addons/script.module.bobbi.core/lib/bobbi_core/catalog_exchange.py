"""Exchange only explicit, user-authored direct catalogs. No plugin or account enumeration."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import posixpath
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile
from pathlib import PurePath
from uuid import NAMESPACE_URL, uuid5

from .library_contract import MAX_CATALOG_BYTES, MAX_ITEMS, LibraryError, _json, import_catalog, validate_source

SHEET = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


def from_file(raw, name, source_id=None):
    if len(raw)>MAX_CATALOG_BYTES:raise LibraryError('CATALOG_TOO_LARGE')
    if name.lower().endswith('.xlsx'):
        source=spreadsheet(raw,PurePath(name.replace('\\','/')).stem,source_id)
    else:
        doc=_json(raw)
        if isinstance(doc,dict) and doc.get('schema')=='bobbi-personal-catalog-1':
            source=open_portable(raw)
            if source_id and source_id!=source.id:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            return source
        source=import_catalog(raw,source_id)
    return source if source_id else replace(source,id=uuid5(NAMESPACE_URL,'bobbi:catalog:'+source.name.casefold()).hex)


def spreadsheet(raw, name, source_id=None):
    """Read a single data sheet; only cell values are input. Do not execute formulae or links."""
    if len(raw) > MAX_CATALOG_BYTES:
        raise LibraryError('CATALOG_TOO_LARGE')
    try:
        with ZipFile(BytesIO(raw)) as z:
            entries = z.infolist()
            if (len(entries) > 160 or sum(e.file_size for e in entries) > 12*1024*1024 or
                    len(set(z.namelist())) != len(entries) or any(e.flag_bits & 1 for e in entries)):
                raise LibraryError('CATALOG_TOO_LARGE')
            def read(path):
                data = z.read(path)
                if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper() or b'\0' in data:
                    raise LibraryError('INVALID_SPREADSHEET')
                return ET.fromstring(data)
            book = read('xl/workbook.xml')
            sheets = [s for s in book.findall(SHEET+'sheets/'+SHEET+'sheet') if s.get('state','visible')=='visible']
            if len(sheets) != 1:
                raise LibraryError('INVALID_SPREADSHEET')
            rels = [r for r in read('xl/_rels/workbook.xml.rels') if r.get('Id') == sheets[0].get(REL+'id')
                    and r.get('Type','').endswith('/worksheet') and r.get('TargetMode','Internal')=='Internal']
            if len(rels)!=1:
                raise LibraryError('INVALID_SPREADSHEET')
            target=rels[0].attrib['Target']
            path = target.lstrip('/') if target.startswith('/') else posixpath.join('xl',target)
            if not re.fullmatch(r'xl/worksheets/[A-Za-z0-9_.-]+\.xml',path):
                raise LibraryError('INVALID_SPREADSHEET')
            strings = []
            if 'xl/sharedStrings.xml' in z.namelist():
                strings = [''.join(t.text or '' for t in si.iter(SHEET+'t'))
                           for si in read('xl/sharedStrings.xml').findall(SHEET+'si')]
            cols={'id':'id','编号':'id','title':'title','片名':'title','url':'url','直链':'url','year':'year','年份':'year'}
            fields, items = {}, []
            for row in read(path).findall(SHEET+'sheetData/'+SHEET+'row'):
                cells={}
                for c in row.findall(SHEET+'c'):
                    if c.find(SHEET+'f') is not None:
                        raise LibraryError('INVALID_SPREADSHEET')
                    col=re.fullmatch(r'([A-Z]{1,3})[1-9][0-9]{0,6}',c.attrib['r'])
                    if not col or col[1] in cells:
                        raise LibraryError('INVALID_SPREADSHEET')
                    kind = c.get('t','n'); value = c.findtext(SHEET+'v','')
                    if kind=='s':
                        if not re.fullmatch('[0-9]{1,6}',value):
                            raise LibraryError('INVALID_SPREADSHEET')
                        value = strings[int(value)]
                    elif kind=='inlineStr':
                        value=''.join(t.text or '' for t in c.iter(SHEET+'t'))
                    elif kind not in ('str','n'):
                        raise LibraryError('INVALID_SPREADSHEET')
                    if value.strip():
                        cells[col[1]] = value.strip()
                if not cells: continue
                if not fields:
                    fields={col:cols[val.casefold()] for col,val in cells.items()}
                    if not {'title','url'}<=set(fields.values()) or len(set(fields.values()))!=len(fields):
                        raise LibraryError('INVALID_SPREADSHEET')
                    continue
                item={fields[col]:val for col,val in cells.items()}
                if not {'title','url'} <= item.keys(): raise LibraryError('INVALID_SPREADSHEET')
                if 'year' in item: item['year']=int(item['year'])
                if 'id' not in item: item['id']=sha256(item['url'].encode()).hexdigest()
                if len(items)>=MAX_ITEMS: raise LibraryError('CATALOG_TOO_LARGE')
                items.append(item)
    except LibraryError:
        raise
    except (ValueError, KeyError, IndexError, OSError, RuntimeError, BadZipFile, ET.ParseError, OverflowError):
        raise LibraryError('INVALID_SPREADSHEET') from None
    return import_catalog(json.dumps(dict(schema='bobbi-library-v1',name=name,items=items),ensure_ascii=False),source_id)


def changes(previous, incoming):
    old = {item.id:item for item in previous.items} if previous else {}
    new = {item.id:item for item in incoming.items}
    return {key:tuple(rows) for key,rows in (
        ('added',(v for k,v in new.items() if k not in old)),
        ('changed',(v for k,v in new.items() if k in old and v!=old[k])),
        ('removed',(v for k,v in old.items() if k not in new)))}


def merge_missing(previous, incoming):
    ids = {i.id for i in previous.items}
    return validate_source(replace(previous,items=previous.items+tuple(i for i in incoming.items if i.id not in ids)))


def entry_key(source_id, entry):
    url = urlsplit(entry.url)
    return sha256(json.dumps([source_id,entry.id,url.scheme,url.netloc,url.path],ensure_ascii=False,
                             separators=(',',':')).encode()).hexdigest()


def portable(source):
    """The only outgoing sync representation; temporary request arguments never leave the TV."""
    validate_source(source)
    if source.kind != 'catalog' or any(urlsplit(i.url).query for i in source.items):
        raise LibraryError('CATALOG_NOT_PORTABLE')
    body = dict(schema='bobbi-personal-catalog-1',id=source.id,name=source.name,
                items=[dict(id=i.id,title=i.title,url=i.url,year=i.year,size=i.size,modified=i.modified) for i in source.items])
    data = json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
    if len(data)>MAX_CATALOG_BYTES:raise LibraryError('CATALOG_TOO_LARGE')
    return data


def open_portable(raw):
    if len(raw)>MAX_CATALOG_BYTES:raise LibraryError('CATALOG_TOO_LARGE')
    doc = _json(raw)
    if not isinstance(doc,dict) or set(doc)!= {'schema','id','name','items'} or doc['schema']!='bobbi-personal-catalog-1' or not isinstance(doc['id'],str) or not re.fullmatch('[0-9a-f]{32}',doc['id']):
        raise LibraryError('INVALID_DOCUMENT')
    src=import_catalog(json.dumps(dict(schema='bobbi-library-v1',name=doc['name'],items=doc['items']),ensure_ascii=False), doc['id'])
    portable(src)
    return src
