from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import ssl
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs,urlsplit
from zipfile import ZipFile
from datetime import datetime,timedelta,timezone

import pytest

from bobbi_core.catalog_exchange import REL,SHEET,entry_key,open_portable,portable,spreadsheet
from bobbi_platform.catalog_transfer import DavCatalog,export_document,export_strm,import_source,snapshot
from bobbi_platform.libraries import LibraryError,Registry,import_catalog,vfs_source


def workbook(*,formula=False, broken=False):
    b=BytesIO();ns=SHEET[1:-1]
    with ZipFile(b,'w') as z:
        z.writestr('xl/workbook.xml', f'<workbook xmlns="{ns}" xmlns:r="{REL[1:-1]}"><sheets><sheet name="片库" r:id="rId2"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels','<Relationships><Relationship Id="rId2" Type="x/worksheet" Target="worksheets/sheet2.xml"/></Relationships>')
        z.writestr('xl/sharedStrings.xml',f'<sst xmlns="{ns}"><si><t>直链</t></si><si><t>片名</t></si></sst>')
        rows=['<row><c r="A1" t="s"><v>1</v></c><c r="C1" t="s"><v>0</v></c><c r="D1" t="inlineStr"><is><t>年份</t></is></c></row>']
        for i,year in enumerate((1985,2025),2):
            rows.append(f'<row><c r="A{i}" t="inlineStr"><is><t>Twin 同名</t></is></c><c r="C{i}" t="inlineStr"><is><t>https://media.invalid/film-{i}.mp4</t></is></c><c r="D{i}">'+('<f>1+1</f>' if formula else '')+f'<v>{year}</v></c></row>')
        z.writestr('xl/worksheets/sheet2.xml',f'<worksheet xmlns="{ns}"><sheetData>'+''.join(rows)+'</sheetData></worksheet>')
    return b.getvalue() if not broken else b.getvalue()[:30]


def test_excel_duplicate_titles_preserve_editions_shared_strings_and_reject_partial_files():
    source=spreadsheet(workbook(),'Studio','a'*32)
    assert [r.year for r in source.items]==[1985,2025] and len({r.id for r in source.items})==2
    for raw in (workbook(formula=True),workbook(broken=True)):
        with pytest.raises(LibraryError,match='INVALID_SPREADSHEET'):spreadsheet(raw,'Studio')


def test_duplicate_import_changed_during_preview_and_unbind_never_overwrites(tmp_path):
    doc=spreadsheet(workbook(),'Studio','b'*32)
    notices=[]
    dialog=SimpleNamespace(notification=lambda *args:notices.append(args))
    with closing(Registry(tmp_path/'A'/'libraries.sqlite3')) as a,closing(Registry(tmp_path/'B'/'libraries.sqlite3')) as b:
        assert import_source(dialog,a,doc,(None,None))
        opened=open_portable((tmp_path/export_document(doc,tmp_path)).read_bytes())
        assert import_source(dialog,b,opened,(None,None))
        snap=snapshot(b,doc.id)
        assert not import_source(dialog,b,opened,snap) and snapshot(b,doc.id)==snap
        new=replace(doc,items=(replace(doc.items[0],year=1970),))
        assert len(notices)==3
        def change(*args):
            b.save(replace(doc,name='TV B edit'),expected_snapshot=snap)
            return 1
        dialog.select=change
        with pytest.raises(LibraryError,match='CATALOG_AUTHORITY_CHANGED'):
            import_source(dialog,b,new,snap)
        with pytest.raises(LibraryError,match='CATALOG_AUTHORITY_CHANGED'):
            b.remove(doc.id,expected_snapshot=snap)
        assert b.get(doc.id).name=='TV B edit' and a.get(doc.id).name=='Studio'


def test_preview_explains_renamed_library_changed_cut_and_url_without_disclosing_the_link():
    from bobbi_platform.catalog_transfer import preview
    original=spreadsheet(workbook(),'TV Library','b'*32)
    new=replace(original,name='My films',items=(replace(original.items[0],year=1997,url='https://media.invalid/private.mp4?temp=never-display'),*original.items[1:]))
    screens=[]
    dialog=SimpleNamespace(select=lambda title,choices:screens.append(title+str(choices)) or 0)
    assert preview(dialog,original,new)==original
    assert '1' in screens[0] and ('更新' in screens[0] or 'Update' in screens[0])
    assert 'media.invalid' not in screens[0] and 'never-display' not in screens[0]
    assert preview(dialog,original,replace(original,name='Other name'))==original


def test_local_favourite_and_cover_do_not_change_playback_or_leave_with_shared_content(tmp_path):
    src = spreadsheet(workbook(), 'Studio', 'a'*32)
    cover = str(tmp_path/'film poster.jpg')
    with closing(Registry(tmp_path/'tv.sqlite')) as store:
        store.save(src)
        observed = store.source_snapshot(src.id)
        store.set_catalog_card(observed, (False, ''), True, cover)
        assert store.catalog_cards() == {src.id:(True, cover)}
        assert store.source_snapshot(src.id) == observed
        assert b'film poster' not in portable(store.get(src.id))
        with pytest.raises(LibraryError, match='CATALOG_AUTHORITY_CHANGED'):
            store.set_catalog_card(observed, (False, ''), False, '')
        with pytest.raises(LibraryError, match='INVALID_LOCATION'):
            store.set_catalog_card(observed, (True, cover), True, 'https://example.org/film.jpg')
        store.remove(src.id, expected_snapshot=observed)
        store.save(src)
        assert not store.catalog_cards()
        with pytest.raises(LibraryError, match='CATALOG_AUTHORITY_CHANGED'):
            store.set_catalog_card(observed, (False, ''), True, cover)


def test_strm_contains_only_a_local_reference_and_can_resume_missing_files(tmp_path):
    src=spreadsheet(workbook(),'Studio','a'*32)
    protected=replace(src,items=(replace(src.items[0],id='opaque?token=private',url=src.items[0].url+'?signature=short-lived'),src.items[1]))
    with pytest.raises(LibraryError,match='CATALOG_NOT_PORTABLE'):portable(protected)
    with pytest.raises(LibraryError,match='CATALOG_NOT_PORTABLE'):portable(vfs_source('NAS','smb://name:password@nas/movies'))
    assert export_strm(protected,tmp_path)==(2,0)
    a,b=sorted(tmp_path.rglob('*.strm'));data=a.read_text()+b.read_text()
    assert 'short-lived' not in data and 'private' not in data and 'media.invalid' not in data
    assert {parse_qs(urlsplit(x).query)['key'][0] for x in data.splitlines()}=={entry_key(src.id,row) for row in protected.items}
    b.unlink();assert export_strm(protected,tmp_path)==(1,1)
    b.write_bytes(b'Edited by user')
    with pytest.raises(LibraryError,match='CATALOG_EXPORT_CONFLICT'):export_strm(protected,tmp_path)
    assert b.read_bytes()==b'Edited by user'


def test_conditional_https_two_devices_conflict_and_lost_ack(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes,serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
          .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]),False).sign(key,hashes.SHA256()))
    cp,kp=tmp_path/'test.pem',tmp_path/'test.key'
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);ctx.load_cert_chain(cp,kp)
    trust=ssl.create_default_context(cafile=str(cp))
    state=SimpleNamespace(raw=None,tag=None,lose=False,puts=0)
    class Service(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_GET(self):
            self.send_response(200 if state.raw else 404)
            if state.tag:self.send_header('ETag',state.tag)
            self.end_headers()
            if state.raw:self.wfile.write(state.raw)
        def do_PUT(self):
            payload=self.rfile.read(int(self.headers['Content-Length']))
            if not ((not state.raw and self.headers.get('If-None-Match')=='*') or
                    (state.raw and self.headers.get('If-Match')==state.tag)):
                self.send_error(412);return
            state.raw=payload;state.tag='"'+sha256(payload).hexdigest()+'"';state.puts+=1
            if state.lose:self.close_connection=True;return
            self.send_response(204);self.end_headers()
    with ThreadingHTTPServer(('localhost',0),Service) as server:
        server.socket=ctx.wrap_socket(server.socket,server_side=True)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            doc=spreadsheet(workbook(),'Studio','a'*32)
            host=vfs_source('My share','davs://localhost:%d/dav/'%server.server_port)
            make=lambda:DavCatalog(host,doc.id,lambda h,p,timeout:HTTPSConnection(h,p,timeout=timeout,context=trust))
            a,b=make(),make()
            assert a.publish(doc,*a.read())
            stale=b.read()
            changed=replace(doc,name='TV A')
            state.lose=True
            with pytest.raises(LibraryError,match='CATALOG_DAV_FAILED'):a.publish(changed,*a.read())
            state.lose=False
            assert not a.publish(changed,*a.read()) and state.puts==2
            with pytest.raises(LibraryError,match='CATALOG_AUTHORITY_CHANGED'):b.publish(replace(doc,name='TV B'),*stale)
            assert b.read()[0]==changed and state.puts==2
        finally:server.shutdown();thread.join()


@pytest.mark.parametrize('conflict', ['none', 'before', 'after'])
def test_dav_without_strong_validator_rechecks_before_and_after_publish(conflict):
    from bobbi_platform.catalog_transfer import DavCatalog
    doc = spreadsheet(workbook(),'TV Library','b'*32)
    updated = replace(doc, name='Updated')
    dav = object.__new__(DavCatalog)
    dav.ident = doc.id
    before = replace(doc,name='Changed') if conflict == 'before' else doc
    after = doc if conflict == 'after' else updated
    replies = iter([(before,None),(after,None)])
    dav.read = lambda: next(replies)
    sent=[]
    dav.request = lambda *args: sent.append(args)
    if conflict == 'none':
        assert dav.publish(updated,doc,None)
    else:
        with pytest.raises(LibraryError, match='CATALOG_AUTHORITY_CHANGED'):
            dav.publish(updated,doc,None)
    assert len(sent) == int(conflict!='before')
    if sent:
        assert sent[0][0]=='PUT' and 'If-Match' not in sent[0][1] and 'If-None-Match' not in sent[0][1]
