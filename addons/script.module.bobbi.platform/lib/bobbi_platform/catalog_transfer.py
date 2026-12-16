"""User-triggered exchange for one personal direct catalog, using the existing Registry."""
import base64
import hashlib
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
import re
from urllib.parse import urlsplit

from bobbi_core.catalog_exchange import changes, entry_key, merge_missing, open_portable, portable
from bobbi_core.library_contract import MAX_CATALOG_BYTES, LibraryError
from .i18n import is_english


def _t(zh,en):
    return en if is_english() else zh


def snapshot(store, ident):
    try:
        return store.source_snapshot(ident)
    except LibraryError as exc:
        if exc.code=='SOURCE_NOT_FOUND':return None,None
        raise


def preview(dialog, before, incoming, *, remote=False):
    """Keep unmatched records unless the user explicitly chooses replacement."""
    diff = changes(before,incoming)
    labels = [_t('新增','Added'),_t('修改','Changed'),_t('移除','Removed')]
    def text(value):
        return value.replace('[','［').replace(']','］')
    def edition(item):
        return text(item.title)+(' (%d)'%item.year if item.year else '')
    rename=before is not None and before.name!=incoming.name
    old={i.id:i for i in before.items} if before else {}
    details = [_t('库名','Library name')+'  '+text(before.name)+' → '+text(incoming.name)] if rename else []
    for (kind,rows),label in zip(diff.items(),labels):
        details.append(label+' '+str(len(rows)))
        for i in rows[:8]:
            value=edition(i)
            if kind=='changed':
                previous=old[i.id]
                if edition(previous)!=value:value=edition(previous)+' → '+value
                if previous.url!=i.url:value+=' · '+_t('播放地址已变更','Playback address changed')
            details.append('  '+value)
        if len(rows)>8:details.append('  …')
    if before==incoming:
        dialog.ok(incoming.name,_t('内容相同，无需再次导入。','Already up to date.'))
        return None
    dialog.textviewer(_t('预览片库变更','Preview catalog changes'),'\n'.join(details))
    if before is not None and (rename or diff['changed'] or diff['removed']):
        choices=[(_t('保留远端，只添加新条目','Keep remote entries; add new entries only') if remote
                  else _t('保留本机，只添加新条目','Keep local entries; add new entries only')),
                 _t('使用导入版本（含上方移除项）','Use imported version, including removals')]
        picked=dialog.select(incoming.name,choices)
        if picked==0:return merge_missing(before,incoming)
        return incoming if picked==1 else None
    return incoming if dialog.yesno(incoming.name,_t('保存预览中的变更？','Save the previewed changes?')) else None


def import_source(dialog, store, source, observed, current=lambda:None, *, apply=None):
    candidate=preview(dialog,observed[0],source)
    if candidate is None or candidate==observed[0]:return False
    def write():
        current()
        store.save(candidate,expected_snapshot=observed)
    if apply is not None:
        return apply(write)
    write()
    return True


def export_strm(source, directory):
    """Only opaque titles/keys and a Bobbi route; never embed a media URL or session."""
    if source.kind!='catalog':raise LibraryError('CATALOG_NOT_PORTABLE')
    folder=Path(directory)
    if not folder.is_absolute() or not folder.is_dir() or folder.resolve()!=folder:
        raise LibraryError('INVALID_LOCATION')
    target=folder/('Bobbi-'+source.id)
    target.mkdir(exist_ok=True)
    if target.resolve()!=target or not target.is_dir(): raise LibraryError('INVALID_LOCATION')
    kept=written=0
    for entry in source.items:
        key=entry_key(source.id,entry)
        title=re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_',entry.title).strip('. ')[:58]
        # Prefix avoids Windows reserved names, suffix distinguishes editions and same-name titles.
        name='Film '+title+' - '+key[:16]+'.strm'
        f=target/name
        data=('plugin://plugin.video.bobbi.library/?action=play&source='+source.id+'&key='+key+'\n').encode()
        if f.exists() or f.is_symlink():
            if f.resolve()!=f or not f.is_file() or f.stat().st_size!=len(data) or f.read_bytes()!=data:
                raise LibraryError('CATALOG_EXPORT_CONFLICT')
            kept+=1;continue
        # A pre-existing or user-edited pointer is never overwritten. Re-running resumes missing files.
        with f.open('xb') as handle:handle.write(data)
        written+=1
    return written,kept


def share_code(ident):
    if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{32}',ident):raise LibraryError('INVALID_VALUE')
    return 'B1-'+ident


def export_document(source, directory):
    data=portable(source)
    folder=Path(directory)
    if not folder.is_absolute() or not folder.is_dir() or folder.resolve()!=folder:
        raise LibraryError('INVALID_LOCATION')
    path=folder/(share_code(source.id)+'-'+hashlib.sha256(data).hexdigest()[:16]+'.json')
    try:
        with path.open('xb') as f:f.write(data)
    except FileExistsError:
        if path.resolve()!=path or not path.is_file() or path.stat().st_size!=len(data) or path.read_bytes()!=data:
            raise LibraryError('CATALOG_EXPORT_CONFLICT') from None
    return path.name


class DavCatalog:
    """One conditional document on the user's HTTPS WebDAV. Do not follow redirects."""
    def __init__(self, source, ident, connection=HTTPSConnection):
        url=urlsplit(source.location)
        if source.kind!='vfs' or url.scheme!='davs' or not url.hostname or url.query or url.fragment:
            raise LibraryError('INVALID_LOCATION')
        self.ident=ident
        self.connect=lambda:connection(url.hostname,url.port or 443,timeout=12)
        self.path=url.path.rstrip('/')+'/'+share_code(ident)+'.json'
        self.headers={'Accept':'application/json','Accept-Encoding':'identity'}
        if source.username or source.password:
            auth=base64.b64encode((source.username+':'+source.password).encode()).decode()
            self.headers['Authorization']='Basic '+auth

    def request(self, method, headers=None, data=None):
        c=self.connect()
        try:
            c.request(method,self.path,body=data,headers=dict(self.headers,**(headers or {})))
            r=c.getresponse()
            if r.status==404 and method=='GET':return None,None
            if r.status in (409,412):raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            if r.status not in ((200,) if method=='GET' else (200,201,204)):raise LibraryError('CATALOG_DAV_FAILED')
            raw=r.read(MAX_CATALOG_BYTES+1)
            if len(raw)>MAX_CATALOG_BYTES:raise LibraryError('CATALOG_TOO_LARGE')
            tag=r.getheader('ETag','')
            tag=tag if re.fullmatch(r'"[\x21\x23-\x7e]{1,200}"',tag) else None
            return raw,tag
        except (OSError,HTTPException) as exc:raise LibraryError('CATALOG_DAV_FAILED') from exc
        finally:c.close()

    def read(self):
        raw,tag=self.request('GET')
        if raw is None:return None,None
        source=open_portable(raw)
        if source.id!=self.ident:raise LibraryError('INVALID_DOCUMENT')
        return source,tag

    def publish(self, source, previous, tag):
        if source.id!=self.ident:raise LibraryError('INVALID_DOCUMENT')
        if previous==source:return False
        if previous is not None and not tag:raise LibraryError('CATALOG_DAV_ETAG')
        header={'If-None-Match':'*'} if previous is None else {'If-Match':tag}
        self.request('PUT',dict(header,**{'Content-Type':'application/json'}),portable(source))
        # A write acknowledgement is not proof the stored representation can be imported.
        actual,_=self.read()
        if actual!=source:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        return True


def transfer(dialog,store,*,source=None,current=lambda:None,code=''):
    upload=source is not None
    if upload:
        local=snapshot(store,source.id)
        if local[0]!=source:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        portable(source)
        ident=source.id
    else:
        code=code or dialog.input(_t('输入 WebDAV 片库分享码','Enter the WebDAV catalog code')).strip()
        if not code:return False
        if not re.fullmatch('B1-[0-9a-fA-F]{32}',code):raise LibraryError('INVALID_VALUE')
        ident=code[3:].lower();local=snapshot(store,ident)
        if local[0] is not None and local[0].kind!='catalog':raise LibraryError('CATALOG_AUTHORITY_CHANGED')
    hosts=[r for r in store.sources() if r.kind=='vfs' and urlsplit(r.location).scheme=='davs']
    if not hosts:
        dialog.ok('WebDAV',_t('先在“添加来源”中配置自己的 HTTPS WebDAV 目录。','First configure your HTTPS WebDAV folder under Add Source.'));return False
    i=dialog.select(_t('选择分享目录','Choose a shared folder'),[r.name for r in hosts])
    if not 0<=i<len(hosts):return False
    h=hosts[i];hs=snapshot(store,h.id)
    def check():
        current()
        if hs[0]!=h or snapshot(store,h.id)!=hs or snapshot(store,ident)!=local:
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')
    check()
    dav=DavCatalog(h,ident);remote,tag=dav.read();check()
    if not upload:
        if remote is None:raise LibraryError('SOURCE_NOT_FOUND')
        return import_source(dialog,store,remote,local,check)
    chosen=source if remote==source else preview(dialog,remote,source,remote=True)
    if chosen is None:return False
    check();dav.publish(chosen,remote,tag)
    dialog.ok(_t('WebDAV 片库分享码','WebDAV catalog code'),share_code(ident))
    return False  # Upload did not edit the local Registry.
